#import "HTTPServer.h"
#import "SimCommon.h"
#import "ObjCGuard.h"
#import "CaptureEngine.h"
#import "HIDInputEngine.h"
#import "AXBridge.h"
#import "ToolsEngine.h"
#import "LogMonitor.h"

#import <sys/socket.h>
#import <netinet/in.h>
#import <netinet/tcp.h>
#import <arpa/inet.h>
#import <unistd.h>
#import <errno.h>
#import <signal.h>
#import <stdatomic.h>
#import <CommonCrypto/CommonDigest.h>

static NSString *gTokenFilePath = nil;
static atomic_int gAVCCActive = 0;
static atomic_int gMJPEGActive = 0;

static NSString *ReasonPhrase(int code) {
    switch (code) {
        case 200: return @"OK";
        case 201: return @"Created";
        case 204: return @"No Content";
        case 400: return @"Bad Request";
        case 401: return @"Unauthorized";
        case 403: return @"Forbidden";
        case 404: return @"Not Found";
        case 405: return @"Method Not Allowed";
        case 500: return @"Internal Server Error";
        case 502: return @"Bad Gateway";
        case 503: return @"Service Unavailable";
        default: return @"OK";
    }
}

static BOOL sendAll(int fd, const uint8_t *bytes, size_t len) {
    size_t off = 0;
    while (off < len) {
        ssize_t n = send(fd, bytes + off, len - off, 0);
        if (n <= 0) {
            if (n < 0 && errno == EINTR) continue;
            return NO;
        }
        off += (size_t)n;
    }
    return YES;
}

static BOOL sendAllData(int fd, NSData *d) {
    return d.length ? sendAll(fd, (const uint8_t *)d.bytes, d.length) : YES;
}

static BOOL sendRawStr(int fd, NSString *s) {
    return sendAllData(fd, [s dataUsingEncoding:NSUTF8StringEncoding]);
}

static void sendResp(int fd, int status, NSString *ctype, NSData *body) {
    if (!body) body = [NSData data];
    NSString *hdr = [NSString stringWithFormat:
        @"HTTP/1.1 %d %@\r\nContent-Type: %@\r\nContent-Length: %lu\r\n"
        @"Access-Control-Allow-Origin: *\r\n"
        @"Access-Control-Allow-Headers: *\r\n"
        @"Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n"
        @"Cache-Control: no-store\r\nConnection: close\r\n\r\n",
        status, ReasonPhrase(status), ctype ?: @"application/octet-stream", (unsigned long)body.length];
    NSMutableData *all = [NSMutableData dataWithData:[hdr dataUsingEncoding:NSUTF8StringEncoding]];
    [all appendData:body];
    sendAllData(fd, all);
}

static void sendJson(int fd, int status, id obj) {
    sendResp(fd, status, @"application/json; charset=utf-8", XCJSONData(obj));
}

static void sendStreamHead(int fd, NSString *ctype) {
    sendRawStr(fd, [NSString stringWithFormat:
        @"HTTP/1.1 200 OK\r\nContent-Type: %@\r\nTransfer-Encoding: chunked\r\n"
        @"Access-Control-Allow-Origin: *\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n", ctype]);
}

static BOOL sendChunk(int fd, NSData *payload) {
    size_t len = payload.length;
    NSMutableData *out = [NSMutableData dataWithCapacity:len + 32];
    char line[32];
    int n = snprintf(line, sizeof(line), "%zx\r\n", len);
    [out appendBytes:line length:(NSUInteger)n];
    if (len) [out appendBytes:payload.bytes length:len];
    [out appendBytes:"\r\n" length:2];
    return sendAllData(fd, out);
}

static NSData *AVCCEnvelope(uint8_t tag, NSData *payload) {
    uint32_t L = (uint32_t)(1 + payload.length);
    uint8_t hdr[5] = {(uint8_t)((L >> 24) & 0xFF), (uint8_t)((L >> 16) & 0xFF), (uint8_t)((L >> 8) & 0xFF), (uint8_t)(L & 0xFF), tag};
    NSMutableData *d = [NSMutableData dataWithBytes:hdr length:5];
    if (payload.length) [d appendData:payload];
    return d;
}

static NSString *URIDecode(NSString *s) {
    if (![s isKindOfClass:[NSString class]]) return @"";
    NSString *plus = [s stringByReplacingOccurrencesOfString:@"+" withString:@" "];
    return [plus stringByRemovingPercentEncoding] ?: plus;
}

static BOOL LooksLikeUDID(NSString *s) {
    if (![s isKindOfClass:[NSString class]]) return NO;
    if (s.length == 36) return [s componentsSeparatedByString:@"-"].count == 5;
    if (s.length == 32) return [[NSCharacterSet alphanumericCharacterSet] isSupersetOfSet:[NSCharacterSet characterSetWithCharactersInString:s]];
    return NO;
}

static NSDictionary *ReadBodyDict(NSData *body) {
    if (!body.length) return @{};
    id obj = XCJSONParse(body);
    if ([obj isKindOfClass:[NSDictionary class]]) return obj;
    return @{};
}

static int QueryInt(NSDictionary *query, NSString *key, int defVal, int minV, int maxV) {
    NSString *s = query[key];
    if (![s isKindOfClass:[NSString class]] || !s.length) return defVal;
    int v = [s intValue];
    if (v < minV) return minV;
    if (v > maxV) return maxV;
    return v;
}

static void StreamAVCC(int fd, NSString *u, NSDictionary *query) {
    if (atomic_load(&gAVCCActive) >= 8) {
        sendJson(fd, 503, @{@"ok": @NO, @"error": @"too_many_avcc_streams"});
        return;
    }
    atomic_fetch_add(&gAVCCActive, 1);
    @try {
    XCFrameSource *fs = [XCFrameSource sharedForUDID:u];
    if (!fs) { sendJson(fd, 404, @{@"ok": @NO, @"error": @"device not found"}); return; }
    [fs start];
    int maxW = QueryInt(query, @"w", QueryInt(query, @"maxw", 960, 320, 1920), 320, 1920) & ~1;
    int fps = QueryInt(query, @"fps", 60, 10, 120);
    int64_t bitrate = (int64_t)maxW * (int64_t)maxW * 9;
    if (query[@"bitrate"]) {
        int64_t b = [query[@"bitrate"] longLongValue];
        if (b >= 1000000 && b <= 20000000) bitrate = b;
    }
    if (bitrate < 4000000) bitrate = 4000000;
    if (bitrate > 16000000) bitrate = 16000000;

    sendStreamHead(fd, @"application/octet-stream");

    NSData *jpg = [fs streamJPEGDataWithMaxWidth:maxW quality:0.8 genOut:nil];
    if (jpg.length && !sendChunk(fd, AVCCEnvelope(4, jpg))) return;

    XCH264Encoder *enc = [[XCH264Encoder alloc] initWithBitrate:bitrate fps:fps];
    uint64_t cursorGen = 0;
    uint64_t lastEncodedGen = 0;
    NSTimeInterval lastSentAt = 0;
    NSTimeInterval lastKeyAt = 0;
    BOOL needKey = YES;
    BOOL needIdleFlush = NO;
    NSData *lastAvcc = nil;
    NSData *keepaliveChunk = AVCCEnvelope(5, [NSData dataWithBytes:"k" length:1]);

    while (YES) {
        @autoreleasepool {
            uint64_t g2 = cursorGen;
            CVPixelBufferRef pb = [fs waitForStreamFrameAfterGen:cursorGen timeout:0.05 maxWidth:maxW genOut:&g2];
            NSTimeInterval now = [NSDate date].timeIntervalSince1970;
            if (!pb) {
                if (now - lastSentAt >= 1.0) {
                    if (!sendChunk(fd, keepaliveChunk)) break;
                    lastSentAt = now;
                }
                continue;
            }
            cursorGen = g2;

            BOOL keyReq = [XCInputEngine consumeKeyframeRequest:u];
            BOOL hasNewFrame = (g2 != lastEncodedGen);
            if (!hasNewFrame && !needKey && !keyReq) {
                if (needIdleFlush) {
                    NSDictionary *rf = [enc encodePixelBuffer:pb forceKeyframe:NO];
                    if ([rf isKindOfClass:[NSDictionary class]] && [rf[@"ok"] boolValue] && ![rf[@"dropped"] boolValue] && [rf[@"data"] length]) {
                        if (!sendChunk(fd, AVCCEnvelope(3, rf[@"data"]))) { CVPixelBufferRelease(pb); break; }
                        lastSentAt = [NSDate date].timeIntervalSince1970;
                    }
                    needIdleFlush = NO;
                    CVPixelBufferRelease(pb);
                    continue;
                }
                if (now - lastSentAt >= 1.0) {
                    if (!sendChunk(fd, keepaliveChunk)) break;
                    lastSentAt = now;
                }
                CVPixelBufferRelease(pb);
                continue;
            }
            BOOL wantKey = needKey || keyReq || (now - lastKeyAt > 5.0);

            NSDictionary *r = [enc encodePixelBuffer:pb forceKeyframe:wantKey];
            if (![r isKindOfClass:[NSDictionary class]] || ![r[@"ok"] boolValue] || [r[@"dropped"] boolValue]) {
                CVPixelBufferRelease(pb);
                needKey = YES;
                continue;
            }
            NSData *data = r[@"data"];
            NSData *avcc = r[@"avcc"];
            BOOL isKey = [r[@"key"] boolValue];
            if (!data.length) {
                CVPixelBufferRelease(pb);
                needKey = YES;
                continue;
            }

            if (isKey && avcc.length && (!lastAvcc || ![avcc isEqualToData:lastAvcc])) {
                if (!sendChunk(fd, AVCCEnvelope(1, avcc))) { CVPixelBufferRelease(pb); break; }
                lastAvcc = avcc;
            }
            if (!sendChunk(fd, AVCCEnvelope(isKey ? 2 : 3, data))) { CVPixelBufferRelease(pb); break; }
            lastEncodedGen = g2;
            needKey = NO;
            lastSentAt = [NSDate date].timeIntervalSince1970;
            if (isKey) {
                lastKeyAt = lastSentAt;
                needIdleFlush = NO;
                NSDictionary *r2 = [enc encodePixelBuffer:pb forceKeyframe:NO];
                CVPixelBufferRelease(pb);
                if ([r2 isKindOfClass:[NSDictionary class]] && [r2[@"ok"] boolValue] && ![r2[@"dropped"] boolValue] && [r2[@"data"] length]) {
                    if (!sendChunk(fd, AVCCEnvelope(3, r2[@"data"]))) break;
                    lastSentAt = [NSDate date].timeIntervalSince1970;
                }
                continue;
            }
            CVPixelBufferRelease(pb);
            needIdleFlush = YES;
        }
    }
    } @finally {
        atomic_fetch_sub(&gAVCCActive, 1);
    }
}

static void StreamMJPEG(int fd, NSString *u, NSDictionary *query) {
    if (atomic_load(&gMJPEGActive) >= 8) {
        sendJson(fd, 503, @{@"ok": @NO, @"error": @"too_many_mjpeg_streams"});
        return;
    }
    atomic_fetch_add(&gMJPEGActive, 1);
    @try {
    XCFrameSource *fs = [XCFrameSource sharedForUDID:u];
    if (!fs) { sendJson(fd, 404, @{@"ok": @NO, @"error": @"device not found"}); return; }
    [fs start];
    int maxW = QueryInt(query, @"w", QueryInt(query, @"maxw", 960, 320, 1920), 320, 1920) & ~1;
    int fps = QueryInt(query, @"fps", 30, 5, 60);
    NSTimeInterval interval = 1.0 / (double)fps;
    sendStreamHead(fd, @"multipart/x-mixed-replace; boundary=xcframe");
    uint64_t lastGen = 0;
    NSTimeInterval lastSentAt = 0;
    while (YES) {
        @autoreleasepool {
            uint64_t g = 0;
            NSData *jpg = [fs streamJPEGDataWithMaxWidth:maxW quality:0.75 genOut:&g];
            NSTimeInterval now = [NSDate date].timeIntervalSince1970;
            if (!jpg.length) {
                usleep(20000);
                continue;
            }
            if (g == lastGen && (now - lastSentAt) < 1.0) {
                NSTimeInterval sleepSec = interval - (now - lastSentAt);
                if (sleepSec > 0.002) usleep((useconds_t)(sleepSec * 1000000.0));
                continue;
            }
            NSMutableData *part = [NSMutableData data];
            NSString *h = [NSString stringWithFormat:@"--xcframe\r\nContent-Type: image/jpeg\r\nContent-Length: %lu\r\n\r\n", (unsigned long)jpg.length];
            [part appendData:[h dataUsingEncoding:NSUTF8StringEncoding]];
            [part appendData:jpg];
            [part appendData:[NSData dataWithBytes:"\r\n" length:2]];
            if (!sendChunk(fd, part)) break;
            lastGen = g;
            lastSentAt = [NSDate date].timeIntervalSince1970;
            NSTimeInterval sleepSec = interval - ([NSDate date].timeIntervalSince1970 - now);
            if (sleepSec > 0.002) usleep((useconds_t)(sleepSec * 1000000.0));
        }
    }
    } @finally {
        atomic_fetch_sub(&gMJPEGActive, 1);
    }
}

static NSData *ScreenshotData(NSString *u, BOOL jpeg) {
    XCFrameSource *fs = [XCFrameSource sharedForUDID:u];
    [fs start];
    NSData *d = [fs screenshotDataOfType:(jpeg ? @"jpeg" : @"png") quality:0.95];
    if (d.length > 64) return d;
    NSString *tmp = [NSTemporaryDirectory() stringByAppendingPathComponent:[NSString stringWithFormat:@"xc_shot_%@.%@", [NSUUID UUID].UUIDString, jpeg ? @"jpeg" : @"png"]];
    XCProcResult *r = XCSimctl(jpeg ? @[@"io", u, @"screenshot", @"--type=jpeg", tmp] : @[@"io", u, @"screenshot", tmp], nil, 25);
    NSData *fileD = r.rc == 0 ? [NSData dataWithContentsOfFile:tmp] : nil;
    [[NSFileManager defaultManager] removeItemAtPath:tmp error:nil];
    return fileD;
}

static NSString *XCDeviceOrientationName(NSString *udid) {
    return XCDeviceOrientationNameString(udid);
}

static void DispatchRoute(int fd, NSString *method, NSString *rawTarget, NSDictionary *headers, NSData *bodyData) {
    NSRange qm = [rawTarget rangeOfString:@"?"];
    NSString *rawPath = qm.location != NSNotFound ? [rawTarget substringToIndex:qm.location] : rawTarget;
    NSString *queryStr = qm.location != NSNotFound ? [rawTarget substringFromIndex:qm.location + 1] : @"";
    rawPath = [rawPath stringByRemovingPercentEncoding] ?: rawPath;
    while (rawPath.length > 1 && [rawPath hasSuffix:@"/"]) rawPath = [rawPath substringToIndex:rawPath.length - 1];

    NSMutableDictionary *query = [NSMutableDictionary dictionary];
    for (NSString *pair in [queryStr componentsSeparatedByString:@"&"]) {
        NSRange eq = [pair rangeOfString:@"="];
        if (eq.location == NSNotFound) {
            if (pair.length) query[URIDecode(pair)] = @"";
        } else {
            NSString *k = URIDecode([pair substringToIndex:eq.location]);
            NSString *v = URIDecode([pair substringFromIndex:eq.location + 1]);
            query[k] = v;
        }
    }

    NSMutableArray<NSString *> *segs = [NSMutableArray array];
    for (NSString *s in [rawPath componentsSeparatedByString:@"/"]) if (s.length) [segs addObject:s];
    NSString *m = method.uppercaseString;
    NSDictionary *body = ReadBodyDict(bodyData);

    if ([m isEqualToString:@"OPTIONS"]) {
        sendResp(fd, 204, @"text/plain", nil);
        return;
    }

    NSString *lp = rawPath.lowercaseString;
    if ([lp isEqualToString:@"/health"]) {
        sendJson(fd, 200, @{@"ok": @YES, @"service": @"XCrossSimAgent", @"version": @"1.0", @"pid": @(getpid()), @"hid": XCHIDBackendInfo()});
        return;
    }

    NSString *expectedTok = [[[NSString stringWithContentsOfFile:gTokenFilePath encoding:NSUTF8StringEncoding error:nil] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]] copy];
    NSString *gotTok = headers[@"x-xcross-token"] ?: query[@"token"];
    if (!gotTok.length && [headers[@"authorization"] hasPrefix:@"Bearer "]) {
        gotTok = [headers[@"authorization"] substringFromIndex:7];
    }
    if (!expectedTok.length || ![gotTok isKindOfClass:[NSString class]] || ![gotTok isEqualToString:expectedTok]) {
        sendJson(fd, 401, @{@"ok": @NO, @"error": @"unauthorized"});
        return;
    }

    NSString *pathUdid = nil;
    if (segs.count >= 2 && [segs[0].lowercaseString isEqualToString:@"devices"] && LooksLikeUDID(segs[1])) {
        pathUdid = segs[1];
    }
    NSString *bodyUdid = nil;
    for (NSString *k in @[@"udid", @"device", @"device_udid"]) {
        id v = body[k];
        if ([v isKindOfClass:[NSString class]] && LooksLikeUDID(v)) { bodyUdid = v; break; }
    }
    NSString *effUdid = pathUdid.length ? pathUdid : (bodyUdid ?: (query[@"udid"] ?: query[@"device"]));

    BOOL touchesProtected = NO;
    if (XCIsProtectedUDID(effUdid)) touchesProtected = YES;
    for (NSString *s in segs) if (XCIsProtectedUDID(s)) touchesProtected = YES;
    if (XCIsProtectedUDID(query[@"udid"]) || XCIsProtectedUDID(query[@"device"])) touchesProtected = YES;
    for (NSString *k in @[@"udid", @"device", @"device_udid"]) {
        if ([body[k] isKindOfClass:[NSString class]] && XCIsProtectedUDID(body[k])) touchesProtected = YES;
    }
    if ([lp isEqualToString:@"/simctl"] || (segs.count == 3 && [segs[0].lowercaseString isEqualToString:@"devices"] && [segs[2].lowercaseString isEqualToString:@"simctl"])) {
        id args = body[@"args"];
        if ([args isKindOfClass:[NSArray class]]) {
            for (id a in args) if ([a isKindOfClass:[NSString class]] && XCIsProtectedUDID(a)) touchesProtected = YES;
        }
    }
    if (touchesProtected) {
        NSString *last = segs.lastObject.lowercaseString ?: @"";
        BOOL readOnlyOk = ([lp isEqualToString:@"/devices"] ||
            ([m isEqualToString:@"GET"] && ([last isEqualToString:@"screenshot.png"] || [last isEqualToString:@"screenshot"] || [last isEqualToString:@"state"] || [last isEqualToString:@"state"])));
        if ([segs.lastObject.lowercaseString isEqualToString:@"simctl"]) {
            NSArray *args = body[@"args"];
            if ([args isKindOfClass:[NSArray class]] && args.count && [args[0] isEqual:@"list"]) readOnlyOk = YES;
        }
        if (!readOnlyOk) {
            sendJson(fd, 403, @{@"ok": @NO, @"error": @"protected_udid"});
            return;
        }
    }

    if ([m isEqualToString:@"GET"] && ([lp isEqualToString:@"/devices"] || [lp isEqualToString:@"/api/devices"])) {
        sendJson(fd, 200, @{@"ok": @YES, @"devices": XCListSimDevices()});
        return;
    }

    if ([m isEqualToString:@"GET"] && [lp isEqualToString:@"/debug/capture"]) {
        if (!effUdid.length) { sendJson(fd, 400, @{@"ok": @NO, @"error": @"udid required"}); return; }
        XCFrameSource *fs = [XCFrameSource sharedForUDID:effUdid];
        [fs start];
        NSMutableDictionary *d = [[fs diagnostics] mutableCopy];
        NSObject *dev = XCDeviceForUDID(effUdid);
        CGSize ms = XCDeviceMainScreenSize(dev);
        d[@"mainScreenSize"] = @{@"width": @(ms.width), @"height": @(ms.height)};
        d[@"scale"] = @(XCDeviceScreenScale(dev));
        d[@"orientation"] = XCDeviceOrientationName(effUdid) ?: @"unknown";
        d[@"avccActive"] = @(atomic_load(&gAVCCActive));
        d[@"mjpegActive"] = @(atomic_load(&gMJPEGActive));
        d[@"hid"] = XCHIDBackendInfo();
        d[@"ok"] = @YES;
        sendJson(fd, 200, d);
        return;
    }

    if ([m isEqualToString:@"POST"] && segs.count == 2 && [segs[0].lowercaseString isEqualToString:@"devices"] &&
        ([segs[1].lowercaseString isEqualToString:@"boot"] || [segs[1].lowercaseString isEqualToString:@"shutdown"])) {
        if (!effUdid.length) { sendJson(fd, 400, @{@"ok": @NO, @"error": @"udid required"}); return; }
        NSDictionary *r = [segs[1].lowercaseString isEqualToString:@"boot"] ? XCLifecycleBoot(effUdid) : XCLifecycleShutdown(effUdid);
        sendJson(fd, [r[@"error"] isEqual:@"protected_udid"] ? 403 : 200, r);
        return;
    }

    if ([m isEqualToString:@"POST"] && [lp isEqualToString:@"/simctl"]) {
        NSDictionary *r = XCDispatchTool(@"simctl", effUdid, body);
        sendJson(fd, 200, r);
        return;
    }

    if ([m isEqualToString:@"POST"] && ([lp isEqualToString:@"/tool"] || [lp isEqualToString:@"/api/tool"])) {
        NSString *tn = body[@"tool"] ?: body[@"name"];
        NSMutableDictionary *p = [NSMutableDictionary dictionary];
        if ([body[@"params"] isKindOfClass:[NSDictionary class]]) [p addEntriesFromDictionary:body[@"params"]];
        if ([body[@"args"] isKindOfClass:[NSDictionary class]]) [p addEntriesFromDictionary:body[@"args"]];
        for (NSString *k in body) if (![k isEqualToString:@"params"]) p[k] = body[k];
        NSDictionary *r = XCDispatchTool(tn, effUdid, p);
        if (!r) sendJson(fd, 404, @{@"ok": @NO, @"error": [NSString stringWithFormat:@"unknown tool: %@", tn ?: @""]});
        else sendJson(fd, 200, r);
        return;
    }

    if ([m isEqualToString:@"POST"] && [lp isEqualToString:@"/input"] && effUdid.length) {
        NSDictionary *r = [[XCInputEngine sharedForUDID:effUdid] handleInput:body];
        int st = [r[@"missing"] boolValue] ? 404 : 200;
        sendJson(fd, st, r);
        return;
    }

    if (segs.count >= 2 && [segs[0].lowercaseString isEqualToString:@"devices"] && pathUdid.length) {
        NSString *u = pathUdid;
        NSString *s1 = segs.count >= 3 ? segs[2].lowercaseString : @"";

        if (segs.count == 2 && [m isEqualToString:@"GET"]) {
            for (NSDictionary *d in XCListSimDevices()) {
                if ([d[@"udid"] isEqualToString:u]) {
                    NSMutableDictionary *row = [d mutableCopy];
                    row[@"ok"] = @YES;
                    sendJson(fd, 200, row);
                    return;
                }
            }
            sendJson(fd, 404, @{@"ok": @NO, @"error": @"device not found"});
            return;
        }
        if ([m isEqualToString:@"GET"] && ([s1 isEqualToString:@"screenshot.png"] || [s1 isEqualToString:@"screenshot"] || [s1 isEqualToString:@"screenshot.jpg"] || [s1 isEqualToString:@"screenshot.jpeg"])) {
            BOOL jpeg = [s1 containsString:@"jpg"] || [s1 containsString:@"jpeg"];
            NSData *img = ScreenshotData(u, jpeg);
            if (img.length) sendResp(fd, 200, jpeg ? @"image/jpeg" : @"image/png", img);
            else sendJson(fd, 500, @{@"ok": @NO, @"error": @"screenshot failed"});
            return;
        }
        if ([m isEqualToString:@"GET"] && [s1 isEqualToString:@"state"]) {
            for (NSDictionary *d in XCListSimDevices()) {
                if ([d[@"udid"] isEqualToString:u]) {
                    NSMutableDictionary *row = [d mutableCopy];
                    row[@"ok"] = @YES;
                    sendJson(fd, 200, row);
                    return;
                }
            }
            sendJson(fd, 404, @{@"ok": @NO, @"error": @"device not found"});
            return;
        }
        if ([m isEqualToString:@"GET"] && [s1 isEqualToString:@"stream.avcc"]) {
            StreamAVCC(fd, u, query);
            return;
        }
        if ([m isEqualToString:@"GET"] && [s1 isEqualToString:@"stream.mjpeg"]) {
            StreamMJPEG(fd, u, query);
            return;
        }
        if ([m isEqualToString:@"POST"] && [s1 isEqualToString:@"input"]) {
            NSDictionary *r = [[XCInputEngine sharedForUDID:u] handleInput:body];
            sendJson(fd, [r[@"missing"] boolValue] ? 404 : 200, r);
            return;
        }
        if ([m isEqualToString:@"POST"] && [s1 isEqualToString:@"simctl"]) {
            NSDictionary *r = XCDispatchTool(@"simctl", u, body);
            sendJson(fd, 200, r);
            return;
        }
        if ([m isEqualToString:@"POST"] && [s1 isEqualToString:@"boot"]) {
            NSDictionary *r = XCLifecycleBoot(u);
            sendJson(fd, 200, r);
            return;
        }
        if ([m isEqualToString:@"POST"] && [s1 isEqualToString:@"shutdown"]) {
            NSDictionary *r = XCLifecycleShutdown(u);
            sendJson(fd, 200, r);
            return;
        }
        if ([m isEqualToString:@"GET"] && [s1 isEqualToString:@"ax"]) {
            sendJson(fd, 200, [XCAXBridge axTreeForUDID:u]);
            return;
        }
        if ([m isEqualToString:@"POST"] && ([s1 isEqualToString:@"tap_label"] || [s1 isEqualToString:@"taplabel"])) {
            NSString *lbl = body[@"label"] ?: body[@"text"];
            NSDictionary *r = [XCAXBridge tapLabel:lbl onUDID:u];
            sendJson(fd, 200, r);
            return;
        }
        if ([m isEqualToString:@"GET"] && [s1 isEqualToString:@"logs"]) {
            unsigned long long since = [query[@"since"] longLongValue];
            sendJson(fd, 200, XCGetLogs(u, since));
            return;
        }
        if ([m isEqualToString:@"POST"] && segs.count == 4 && [s1 isEqualToString:@"logs"] && [segs[3].lowercaseString isEqualToString:@"reset"]) {
            sendJson(fd, 200, XCResetLogs(u));
            return;
        }
        if ([m isEqualToString:@"GET"] && [s1 isEqualToString:@"crashes"]) {
            sendJson(fd, 200, XCGetCrashes(u));
            return;
        }
        if ([m isEqualToString:@"GET"] && [s1 isEqualToString:@"crash_file"]) {
            NSString *fp = query[@"path"] ?: query[@"name"] ?: @"";
            NSString *txt = XCCrashFileContent(u, fp);
            if (txt) sendJson(fd, 200, @{@"ok": @YES, @"path": fp, @"content": txt});
            else sendJson(fd, 404, @{@"ok": @NO, @"error": @"crash file not found or outside allowed dirs"});
            return;
        }
        if ([s1 isEqualToString:@"element_at"]) {
            double nx = 0.5, ny = 0.5;
            if (query[@"x"]) nx = [query[@"x"] doubleValue];
            if (query[@"y"]) ny = [query[@"y"] doubleValue];
            if ([body[@"x"] respondsToSelector:@selector(doubleValue)]) nx = [body[@"x"] doubleValue];
            if ([body[@"y"] respondsToSelector:@selector(doubleValue)]) ny = [body[@"y"] doubleValue];
            if ([body[@"nx"] respondsToSelector:@selector(doubleValue)]) nx = [body[@"nx"] doubleValue];
            if ([body[@"ny"] respondsToSelector:@selector(doubleValue)]) ny = [body[@"ny"] doubleValue];
            sendJson(fd, 200, [XCAXBridge hitTestAtX:nx y:ny onUDID:u]);
            return;
        }
        if (segs.count >= 3 && [s1 isEqualToString:@"record_file"]) {
            NSString *path = XCRecordingPath(u);
            NSData *mp4 = [NSData dataWithContentsOfFile:path];
            if (mp4.length) sendResp(fd, 200, @"video/mp4", mp4);
            else sendJson(fd, 404, @{@"ok": @NO, @"error": @"record file not found"});
            return;
        }
        if ([m isEqualToString:@"POST"] && [s1 isEqualToString:@"tool"]) {
            NSString *tn = body[@"tool"] ?: body[@"name"];
            NSMutableDictionary *p = [NSMutableDictionary dictionary];
            if ([body[@"params"] isKindOfClass:[NSDictionary class]]) [p addEntriesFromDictionary:body[@"params"]];
            if ([body[@"args"] isKindOfClass:[NSDictionary class]]) [p addEntriesFromDictionary:body[@"args"]];
            for (NSString *k in body) if (![k isEqualToString:@"params"] && ![k isEqualToString:@"args"]) p[k] = body[k];
            NSDictionary *r = XCDispatchTool(tn, u, p);
            if (!r) sendJson(fd, 404, @{@"ok": @NO, @"error": [NSString stringWithFormat:@"unknown tool: %@", tn ?: @""]});
            else sendJson(fd, 200, r);
            return;
        }
        if ([m isEqualToString:@"POST"] && segs.count == 4 && [s1 isEqualToString:@"tools"]) {
            NSString *tn = segs[3];
            NSMutableDictionary *p = [NSMutableDictionary dictionaryWithDictionary:body];
            if ([body[@"args"] isKindOfClass:[NSDictionary class]]) [p addEntriesFromDictionary:body[@"args"]];
            NSDictionary *r = XCDispatchTool(tn, u, p);
            if (!r) sendJson(fd, 404, @{@"ok": @NO, @"error": [NSString stringWithFormat:@"unknown tool: %@", tn]});
            else sendJson(fd, 200, r);
            return;
        }
        if ([m isEqualToString:@"POST"] && segs.count == 3) {
            NSDictionary *r = XCDispatchTool(segs[2], u, body);
            if (!r) sendJson(fd, 404, @{@"ok": @NO, @"error": [NSString stringWithFormat:@"unknown tool: %@", segs[2]]});
            else sendJson(fd, 200, r);
            return;
        }
    }

    sendJson(fd, 404, @{@"ok": @NO, @"error": @"route not found", @"path": rawPath});
}


static NSString *WSAcceptKey(NSString *key) {
    NSString *raw = [key stringByAppendingString:@"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"];
    NSData *d = [raw dataUsingEncoding:NSUTF8StringEncoding];
    unsigned char digest[CC_SHA1_DIGEST_LENGTH];
    CC_SHA1(d.bytes, (CC_LONG)d.length, digest);
    return [[[NSData alloc] initWithBytes:digest length:sizeof(digest)] base64EncodedStringWithOptions:0];
}

static void WSSendPong(int fd, const uint8_t *payload, size_t len) {
    if (len > 125) len = 125;
    uint8_t hdr[2] = {0x8A, (uint8_t)len};
    sendAll(fd, hdr, 2);
    if (len) sendAll(fd, payload, len);
}

static void HandleInputWebSocket(int fd, NSString *rawTarget, NSDictionary *headers, NSData *initial) {
    NSRange qm = [rawTarget rangeOfString:@"?"];
    NSString *queryStr = qm.location != NSNotFound ? [rawTarget substringFromIndex:qm.location + 1] : @"";
    NSMutableDictionary *query = [NSMutableDictionary dictionary];
    for (NSString *pair in [queryStr componentsSeparatedByString:@"&"]) {
        NSRange eq = [pair rangeOfString:@"="];
        if (eq.location == NSNotFound) {
            if (pair.length) query[URIDecode(pair)] = @"";
        } else {
            query[URIDecode([pair substringToIndex:eq.location])] = URIDecode([pair substringFromIndex:eq.location + 1]);
        }
    }

    NSString *expectedTok = [[[NSString stringWithContentsOfFile:gTokenFilePath encoding:NSUTF8StringEncoding error:nil] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]] copy];
    NSString *gotTok = headers[@"x-xcross-token"] ?: query[@"token"];
    if (!gotTok.length && [headers[@"authorization"] hasPrefix:@"Bearer "]) gotTok = [headers[@"authorization"] substringFromIndex:7];
    if (!expectedTok.length || ![gotTok isKindOfClass:[NSString class]] || ![gotTok isEqualToString:expectedTok]) {
        sendJson(fd, 401, @{@"ok": @NO, @"error": @"unauthorized"});
        return;
    }

    NSString *wsUdid = query[@"udid"];
    if (!wsUdid.length || !LooksLikeUDID(wsUdid)) {
        sendJson(fd, 400, @{@"ok": @NO, @"error": @"valid udid required"});
        return;
    }
    if (XCIsProtectedUDID(wsUdid)) {
        sendJson(fd, 403, @{@"ok": @NO, @"error": @"protected_udid"});
        return;
    }
    XCInputEngine *eng = [XCInputEngine sharedForUDID:wsUdid];
    if (!eng) {
        sendJson(fd, 404, @{@"ok": @NO, @"error": @"input engine unavailable"});
        return;
    }

    NSString *wsKey = headers[@"sec-websocket-key"];
    if (![wsKey isKindOfClass:[NSString class]] || !wsKey.length) {
        sendJson(fd, 400, @{@"ok": @NO, @"error": @"missing Sec-WebSocket-Key"});
        return;
    }
    NSString *accept = WSAcceptKey([wsKey stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceCharacterSet]]);
    NSString *resp = [NSString stringWithFormat:
        @"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: %@\r\n\r\n", accept];
    if (!sendRawStr(fd, resp)) return;

    struct timeval rtv = {180, 0};
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &rtv, sizeof(rtv));
    struct timeval stv = {10, 0};
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &stv, sizeof(stv));

    __block NSMutableData *in = [NSMutableData dataWithData:(initial ?: [NSData data])];
    __block NSUInteger pos = 0;
    BOOL (^ensure)(NSUInteger) = ^BOOL(NSUInteger need) {
        while (in.length - pos < need) {
            uint8_t tmp[8192];
            ssize_t n = recv(fd, tmp, sizeof(tmp), 0);
            if (n <= 0) {
                if (n < 0 && errno == EINTR) continue;
                return NO;
            }
            [in appendBytes:tmp length:(NSUInteger)n];
        }
        return YES;
    };

    NSMutableData *frag = nil;
    NSUInteger fragOp = 0;

    while (YES) {
        @autoreleasepool {
            if (!ensure(2)) break;
            uint8_t b0 = ((const uint8_t *)in.bytes)[pos];
            uint8_t b1 = ((const uint8_t *)in.bytes)[pos + 1];
            BOOL fin = (b0 & 0x80) != 0;
            uint8_t opcode = b0 & 0x0F;
            uint64_t plen = (uint64_t)(b1 & 0x7F);
            NSUInteger hdrLen = 2;
            if (plen == 126) {
                if (!ensure(4)) break;
                const uint8_t *b = (const uint8_t *)in.bytes;
                plen = ((uint64_t)b[pos + 2] << 8) | (uint64_t)b[pos + 3];
                hdrLen = 4;
            } else if (plen == 127) {
                if (!ensure(10)) break;
                const uint8_t *b = (const uint8_t *)in.bytes;
                plen = 0;
                for (int k = 0; k < 8; k++) plen = (plen << 8) | (uint64_t)b[pos + 2 + k];
                hdrLen = 10;
            }
            if (plen > 4ULL * 1024ULL * 1024ULL) break;
            BOOL masked = (b1 & 0x80) != 0;
            NSUInteger maskOff = hdrLen;
            if (masked) hdrLen += 4;
            if (!ensure(hdrLen + (NSUInteger)plen)) break;

            uint8_t *mb = (uint8_t *)in.mutableBytes;
            uint8_t *payload = mb + pos + hdrLen;
            if (masked) {
                uint8_t mk[4];
                memcpy(mk, mb + pos + maskOff, 4);
                for (uint64_t i = 0; i < plen; i++) payload[i] ^= mk[i & 3];
            }

            BOOL handledFrame = NO;
            if (opcode == 0x8) {
                uint8_t closeHdr[2] = {0x88, 0x00};
                sendAll(fd, closeHdr, 2);
                break;
            } else if (opcode == 0x9) {
                WSSendPong(fd, payload, (size_t)plen);
                handledFrame = YES;
            } else if (opcode == 0xA) {
                handledFrame = YES;
            } else if (opcode == 0x0 || opcode == 0x1 || opcode == 0x2) {
                NSData *msgData = nil;
                if (opcode != 0x0) {
                    if (fin) {
                        msgData = [NSData dataWithBytes:payload length:(NSUInteger)plen];
                    } else {
                        frag = [NSMutableData dataWithBytes:payload length:(NSUInteger)plen];
                        fragOp = opcode;
                    }
                } else if (frag) {
                    [frag appendBytes:payload length:(NSUInteger)plen];
                    if (fin) {
                        msgData = [NSData dataWithData:frag];
                        frag = nil;
                    }
                }
                if (msgData && (opcode == 0x1 || opcode == 0x2 || fragOp == 0x1 || fragOp == 0x2)) {
                    id obj = XCJSONParse(msgData);
                    if ([obj isKindOfClass:[NSDictionary class]]) {
                        NSDictionary *dict = (NSDictionary *)obj;
                        NSString *mUdid = [dict[@"udid"] isKindOfClass:[NSString class]] ? dict[@"udid"] : nil;
                        if (mUdid.length && LooksLikeUDID(mUdid) && !XCIsProtectedUDID(mUdid) && ![mUdid isEqualToString:wsUdid]) {
                            XCInputEngine *e2 = [XCInputEngine sharedForUDID:mUdid];
                            if (e2) [e2 handleInputAsync:dict];
                        } else {
                            [eng handleInputAsync:dict];
                        }
                    }
                    if (!fin) { frag = nil; fragOp = 0; }
                }
                handledFrame = YES;
            } else {
                break;
            }

            pos += hdrLen + (NSUInteger)plen;
            if (pos == in.length) {
                [in setLength:0];
                pos = 0;
            } else if (pos > 262144) {
                [in replaceBytesInRange:NSMakeRange(0, pos) withBytes:NULL length:0];
                pos = 0;
            }
            (void)handledFrame;
        }
    }
}

static void HandleConn(int fd) {
    @autoreleasepool {
        @try {
            int one = 1;
            setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
            setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
            struct timeval tv = {10, 0};
            setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
            struct timeval stv = {5, 0};
            setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &stv, sizeof(stv));

            NSMutableData *buf = [NSMutableData data];
            NSRange hdrEnd = NSMakeRange(NSNotFound, 0);
            uint8_t tmp[8192];

            while (buf.length < 131072) {
                ssize_t n = recv(fd, tmp, sizeof(tmp), 0);
                if (n <= 0) return;
                [buf appendBytes:tmp length:(NSUInteger)n];
                NSRange r = [buf rangeOfData:[NSData dataWithBytes:"\r\n\r\n" length:4] options:0 range:NSMakeRange(0, buf.length)];
                if (r.location != NSNotFound) { hdrEnd = r; break; }
            }
            if (hdrEnd.location == NSNotFound) { sendJson(fd, 400, @{@"ok": @NO, @"error": @"bad headers"}); return; }

            NSString *hdrStr = [[NSString alloc] initWithData:[buf subdataWithRange:NSMakeRange(0, hdrEnd.location)] encoding:NSUTF8StringEncoding];
            if (!hdrStr) { sendJson(fd, 400, @{@"ok": @NO, @"error": @"bad encoding"}); return; }
            NSArray *lines = [hdrStr componentsSeparatedByString:@"\r\n"];
            NSString *reqLine = lines.count ? lines[0] : @"";
            NSArray *parts = [reqLine componentsSeparatedByString:@" "];
            if (parts.count < 2) { sendJson(fd, 400, @{@"ok": @NO, @"error": @"bad request line"}); return; }
            NSString *method = parts[0];
            NSString *target = parts[1];

            NSMutableDictionary *headers = [NSMutableDictionary dictionary];
            for (NSUInteger i = 1; i < lines.count; i++) {
                NSRange c = [lines[i] rangeOfString:@":"];
                if (c.location == NSNotFound) continue;
                NSString *k = [[lines[i] substringToIndex:c.location] lowercaseString];
                NSString *v = [[lines[i] substringFromIndex:c.location + 1] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceCharacterSet]];
                headers[k] = v;
            }
            NSUInteger clen = headers[@"content-length"] ? (NSUInteger)[headers[@"content-length"] longLongValue] : 0;
            if (clen > 128 * 1024 * 1024) { sendJson(fd, 413, @{@"ok": @NO, @"error": @"body too large"}); return; }
            if ([[headers[@"expect"] lowercaseString] isEqualToString:@"100-continue"]) {
                sendRawStr(fd, @"HTTP/1.1 100 Continue\r\n\r\n");
            }

            NSData *already = [buf subdataWithRange:NSMakeRange(hdrEnd.location + 4, buf.length - hdrEnd.location - 4)];
            NSMutableData *body = [NSMutableData dataWithData:already];
            while (body.length < clen) {
                ssize_t n = recv(fd, tmp, sizeof(tmp), 0);
                if (n <= 0) break;
                [body appendBytes:tmp length:(NSUInteger)n];
            }
            if (body.length > clen) body.length = clen;

            if ([[method uppercaseString] isEqualToString:@"GET"] && [[headers[@"upgrade"] lowercaseString] isEqualToString:@"websocket"]) {
                HandleInputWebSocket(fd, target, headers, already);
                return;
            }

            DispatchRoute(fd, method, target, headers, body);
        } @catch (NSException *e) {
            XCLog(@"HandleConn exception: %@", e);
            @try { sendJson(fd, 500, @{@"ok": @NO, @"error": e.reason ?: @"internal exception"}); } @catch (__unused NSException *e2) {}
        } @finally {
            close(fd);
        }
    }
}

static void AcceptLoop(int sfd, uint16_t port) {
    int one = 1;
    setsockopt(sfd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(port);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);

    if (bind(sfd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        XCLog(@"XCrossSimAgent bind failed on port %d errno=%d", port, errno);
        close(sfd);
        return;
    }
    if (listen(sfd, 128) != 0) {
        XCLog(@"XCrossSimAgent listen failed");
        close(sfd);
        return;
    }
    XCLog(@"XCrossSimAgent listening on 127.0.0.1:%d", port);
    while (YES) {
        int cfd = accept(sfd, NULL, NULL);
        if (cfd < 0) {
            if (errno == EINTR) continue;
            usleep(50000);
            continue;
        }
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
            HandleConn(cfd);
        });
    }
}

@implementation XCHTTPServer
+ (BOOL)startOnPort:(uint16_t)port tokenFile:(NSString *)tokenFile error:(NSString **)errOut {
    signal(SIGPIPE, SIG_IGN);
    gTokenFilePath = [tokenFile copy];
    int sfd = socket(AF_INET, SOCK_STREAM, 0);
    if (sfd < 0) {
        if (errOut) *errOut = @"socket() failed";
        return NO;
    }
    [NSThread detachNewThreadWithBlock:^{
        AcceptLoop(sfd, port);
    }];
    return YES;
}
@end
