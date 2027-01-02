#import "LogMonitor.h"
#import "SimCommon.h"
#import "ObjCGuard.h"

static NSLock *gLogLock = nil;
static NSMutableDictionary<NSString *, NSMutableArray *> *gLogs = nil;
static NSMutableDictionary<NSString *, NSTask *> *gTasks = nil;
static NSMutableSet<NSString *> *gBootstrapped = nil;
static unsigned long long gSeq = 0;

static void EnsureLogs(void) {
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        gLogLock = [[NSLock alloc] init];
        gLogs = [NSMutableDictionary dictionary];
        gTasks = [NSMutableDictionary dictionary];
        gBootstrapped = [NSMutableSet set];
    });
}

static NSString *CleanMsg(id v) {
    if ([v isKindOfClass:[NSString class]]) return v;
    if (v && [v respondsToSelector:@selector(description)]) return [v description];
    return @"";
}

static void ParseNdjsonLines(NSData *lineData, NSString *udid) {
    NSString *line = [[NSString alloc] initWithData:lineData encoding:NSUTF8StringEncoding];
    if (!line.length || [line characterAtIndex:0] != '{') return;
    NSData *d = [line dataUsingEncoding:NSUTF8StringEncoding];
    id obj = XCJSONParse(d);
    if (![obj isKindOfClass:[NSDictionary class]]) return;
    NSDictionary *j = obj;
    NSString *msg = CleanMsg(j[@"eventMessage"]);
    if (!msg.length) msg = CleanMsg(j[@"composedMessage"]);
    NSString *proc = CleanMsg(j[@"processImagePath"]);
    NSString *lvl = CleanMsg(j[@"logType"]);
    if (!lvl.length) lvl = CleanMsg(j[@"level"]);
    NSString *sub = CleanMsg(j[@"subsystem"]);

    [gLogLock lock];
    gSeq += 1;
    NSMutableArray *arr = gLogs[udid];
    if (!arr) { arr = [NSMutableArray array]; gLogs[udid] = arr; }
    [arr addObject:@{
        @"seq": @(gSeq),
        @"timestamp": CleanMsg(j[@"timestamp"]),
        @"process": proc,
        @"level": lvl,
        @"subsystem": sub,
        @"message": msg,
        @"text": msg
    }];
    while (arr.count > 5000) [arr removeObjectAtIndex:0];
    [gLogLock unlock];
}

@interface XCLogReaderCtx : NSObject
@property (nonatomic, copy) NSString *udid;
@property (nonatomic, strong) NSMutableData *buf;
@property (nonatomic, strong) NSTask *task;
@end

@implementation XCLogReaderCtx
@end

static void DrainAcc(NSMutableData *acc, NSString *udid) {
    while (YES) {
        const uint8_t *bytes = (const uint8_t *)acc.bytes;
        NSUInteger len = acc.length;
        const void *nl = memchr(bytes, '\n', len);
        if (!nl) {
            if (len > 262144) [acc setLength:0];
            break;
        }
        NSUInteger lineLen = (NSUInteger)((const uint8_t *)nl - bytes);
        NSData *line = [NSData dataWithBytes:bytes length:lineLen];
        [acc replaceBytesInRange:NSMakeRange(0, lineLen + 1) withBytes:NULL length:0];
        ParseNdjsonLines(line, udid);
    }
}

static void StartStreamTask(NSString *udid) {
    [gLogLock lock];
    NSTask *existing = gTasks[udid];
    if (existing && existing.isRunning) { [gLogLock unlock]; return; }
    [gLogLock unlock];

    XCLogReaderCtx *ctx = [[XCLogReaderCtx alloc] init];
    ctx.udid = udid;
    ctx.buf = [NSMutableData data];
    NSTask *t = [[NSTask alloc] init];
    ctx.task = t;
    t.launchPath = @"/usr/bin/xcrun";
    t.arguments = @[@"simctl", @"spawn", udid, @"log", @"stream", @"--style", @"ndjson", @"--level", @"info"];
    NSPipe *outPipe = [NSPipe pipe];
    t.standardOutput = outPipe;
    t.standardError = [NSFileHandle fileHandleWithNullDevice];
    t.standardInput = [NSFileHandle fileHandleWithNullDevice];

    NSMutableData *acc = ctx.buf;
    outPipe.fileHandleForReading.readabilityHandler = ^(NSFileHandle *fh) {
        @autoreleasepool {
            NSData *d = [fh availableData];
            if (!d.length) return;
            @synchronized (acc) {
                [acc appendData:d];
                DrainAcc(acc, ctx.udid);
            }
        }
    };
    t.terminationHandler = ^(NSTask *task) {
        outPipe.fileHandleForReading.readabilityHandler = nil;
        [gLogLock lock];
        if (gTasks[udid] == task) [gTasks removeObjectForKey:udid];
        [gLogLock unlock];
    };
    @try {
        [t launch];
        [gLogLock lock];
        gTasks[udid] = t;
        [gLogLock unlock];
    } @catch (__unused NSException *e) {}
}

static void ColdStartLogs(NSString *udid) {
    [gLogLock lock];
    BOOL done = [gBootstrapped containsObject:udid];
    [gLogLock unlock];
    if (done) return;

    XCProcResult *r = XCSimctl(@[@"spawn", udid, @"log", @"show", @"--last", @"30s", @"--style", @"ndjson"], nil, 8);
    if (r.outData.length) {
        NSString *all = r.outString ?: @"";
        NSArray *lines = [all componentsSeparatedByString:@"\n"];
        NSUInteger start = lines.count > 250 ? lines.count - 250 : 0;
        for (NSUInteger i = start; i < lines.count; i++) {
            NSString *ln = [lines[i] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceCharacterSet]];
            if (ln.length > 1) ParseNdjsonLines([ln dataUsingEncoding:NSUTF8StringEncoding], udid);
        }
    }
    [gLogLock lock];
    [gBootstrapped addObject:udid];
    [gLogLock unlock];
}

NSDictionary *XCGetLogs(NSString *udid, unsigned long long sinceSeq) {
    if (XCIsProtectedUDID(udid)) return @{@"ok": @NO, @"error": @"protected_udid"};
    if (!udid.length) return @{@"ok": @NO, @"error": @"udid required"};
    EnsureLogs();
    ColdStartLogs(udid);
    StartStreamTask(udid);

    NSMutableArray *out = [NSMutableArray array];
    unsigned long long maxSeq = sinceSeq;
    [gLogLock lock];
    NSArray *arr = [gLogs[udid] copy] ?: @[];
    for (NSDictionary *e in arr) {
        unsigned long long s = [e[@"seq"] longLongValue];
        if (s > sinceSeq) {
            [out addObject:e];
            if (s > maxSeq) maxSeq = s;
        }
    }
    [gLogLock unlock];
    return @{@"ok": @YES, @"logs": out, @"entries": out, @"lastSeq": @(maxSeq), @"nextSeq": @(maxSeq)};
}

NSDictionary *XCResetLogs(NSString *udid) {
    EnsureLogs();
    [gLogLock lock];
    [gLogs removeObjectForKey:udid];
    [gBootstrapped removeObject:udid];
    [gLogLock unlock];
    return @{@"ok": @YES};
}

void XCInvalidateLogMonitor(NSString *udid) {
    EnsureLogs();
    [gLogLock lock];
    NSTask *t = gTasks[udid];
    [gTasks removeObjectForKey:udid];
    [gBootstrapped removeObject:udid];
    [gLogs removeObjectForKey:udid];
    [gLogLock unlock];
    if (t && t.isRunning) {
        @try { [t terminate]; } @catch (__unused NSException *e) {}
    }
}

static NSArray<NSString *> *CrashDirsForUDID(NSString *udid) {
    NSMutableArray *dirs = [NSMutableArray array];
    NSString *home = NSHomeDirectory();
    NSString *simData = nil;
    NSObject *dev = udid.length ? XCDeviceForUDID(udid) : nil;
    if (dev) {
        id dp = XCKVC(dev, @"dataPath");
        if ([dp isKindOfClass:[NSString class]]) simData = dp;
    }
    if (!simData.length && udid.length) {
        simData = [NSString stringWithFormat:@"%@/Library/Developer/CoreSimulator/Devices/%@/data", home, udid];
    }
    if (simData.length) {
        [dirs addObject:[simData stringByAppendingPathComponent:@"Library/Logs/DiagnosticReports"]];
    }
    [dirs addObject:[home stringByAppendingString:@"/Library/Logs/DiagnosticReports"]];
    return dirs;
}

static NSString *XCReduceBoolStr(id v) {
    return [v isKindOfClass:[NSString class]] ? v : (v ? [v description] : @"");
}

static NSDictionary *XCParseIPS(NSString *path, NSString *fileName) {
    NSMutableDictionary *it = [NSMutableDictionary dictionary];
    it[@"name"] = fileName ?: [path lastPathComponent];
    it[@"path"] = path;
    it[@"exception"] = @"";
    it[@"termination"] = @"";

    NSString *txt = [NSString stringWithContentsOfFile:path encoding:NSUTF8StringEncoding error:nil];
    if (!txt.length) {
        it[@"summary"] = @"";
        return it;
    }
    NSRange nl = [txt rangeOfString:@"\n"];
    NSString *line1 = nl.location != NSNotFound ? [txt substringToIndex:nl.location] : txt;
    NSString *rest = nl.location != NSNotFound ? [txt substringFromIndex:nl.location + 1] : @"";
    NSDictionary *meta = XCJSONParse([line1 dataUsingEncoding:NSUTF8StringEncoding]);
    if (![meta isKindOfClass:[NSDictionary class]]) meta = @{};
    NSDictionary *body = XCJSONParse([rest dataUsingEncoding:NSUTF8StringEncoding]);
    if (![body isKindOfClass:[NSDictionary class]]) body = @{};

    NSString *ts = XCReduceBoolStr(meta[@"timestamp"]);
    if (!ts.length) ts = XCReduceBoolStr(body[@"timestamp"]);
    it[@"time"] = ts;
    it[@"timestamp"] = ts;
    NSString *appName = XCReduceBoolStr(meta[@"name"]);
    if (!appName.length) appName = XCReduceBoolStr(meta[@"app_name"]);
    it[@"appName"] = appName;

    NSString *exc = @"";
    NSDictionary *ex = body[@"exception"];
    if ([ex isKindOfClass:[NSDictionary class]]) {
        NSString *ty = XCReduceBoolStr(ex[@"type"]);
        NSString *sig = XCReduceBoolStr(ex[@"signal"]);
        NSString *sub = XCReduceBoolStr(ex[@"subtype"]);
        NSMutableString *m = [NSMutableString string];
        if (ty.length) [m appendString:ty];
        if (sig.length) [m appendFormat:@" (%@)", sig];
        if (sub.length) [m appendFormat:@": %@", sub];
        exc = m;
    } else if ([ex isKindOfClass:[NSString class]]) {
        exc = (NSString *)ex;
    }
    if (!exc.length) {
        id er = body[@"exceptionReason"];
        if ([er isKindOfClass:[NSString class]]) exc = er;
        else if ([er isKindOfClass:[NSDictionary class]]) exc = XCReduceBoolStr(er[@"reason"]) ?: @"";
    }
    it[@"exception"] = exc;

    NSString *term = @"";
    id tm = body[@"termination"];
    if ([tm isKindOfClass:[NSDictionary class]]) {
        id rs = tm[@"reasons"];
        if ([rs isKindOfClass:[NSArray class]] && [(NSArray *)rs count]) {
            term = [(NSArray *)rs componentsJoinedByString:@"; "];
        } else {
            NSString *ns = XCReduceBoolStr(tm[@"namespace"]);
            NSString *cd = XCReduceBoolStr(tm[@"code"]);
            term = [NSString stringWithFormat:@"%@ %@", ns, cd];
        }
    } else if ([tm isKindOfClass:[NSString class]]) {
        term = tm;
    }
    it[@"termination"] = [term stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceCharacterSet]];

    NSArray *threads = [body[@"threads"] isKindOfClass:[NSArray class]] ? body[@"threads"] : @[];
    NSArray *usedImages = [body[@"usedImages"] isKindOfClass:[NSArray class]] ? body[@"usedImages"] : @[];
    NSInteger ft = body[@"faultingThread"] ? [body[@"faultingThread"] integerValue] : -1;
    if (ft < 0 || ft >= (NSInteger)threads.count) {
        ft = 0;
        for (NSInteger i = 0; i < (NSInteger)threads.count; i++) {
            id t = threads[i];
            if ([t isKindOfClass:[NSDictionary class]] && [t[@"triggered"] boolValue]) { ft = i; break; }
        }
    }
    NSMutableArray *outFrames = [NSMutableArray array];
    if (ft >= 0 && ft < (NSInteger)threads.count && [threads[ft] isKindOfClass:[NSDictionary class]]) {
        NSArray *fr = threads[ft][@"frames"];
        if ([fr isKindOfClass:[NSArray class]]) {
            for (NSUInteger i = 0; i < fr.count && i < 40; i++) {
                id fd = fr[i];
                if (![fd isKindOfClass:[NSDictionary class]]) continue;
                NSInteger ii = [fd[@"imageIndex"] integerValue];
                NSString *img = @"";
                if (ii >= 0 && ii < (NSInteger)usedImages.count && [usedImages[ii] isKindOfClass:[NSDictionary class]]) {
                    img = XCReduceBoolStr(usedImages[ii][@"name"]);
                    if (!img.length) img = [XCReduceBoolStr(usedImages[ii][@"path"]) lastPathComponent];
                }
                NSString *sym = XCReduceBoolStr(fd[@"symbol"]);
                NSNumber *off = fd[@"imageOffset"] ?: fd[@"offset"] ?: @0;
                NSNumber *sloc = fd[@"symbolLocation"] ?: @0;
                [outFrames addObject:@{
                    @"image": img, @"binary": img, @"module": img,
                    @"symbol": sym, @"symbolName": sym,
                    @"offset": off, @"imageOffset": off,
                    @"address": off, @"symbolLocation": sloc
                }];
            }
        }
    }
    it[@"frames"] = outFrames;
    it[@"crashedThreadIndex"] = @(ft);

    NSMutableString *sum = [NSMutableString string];
    if (exc.length) [sum appendString:exc];
    for (NSUInteger i = 0; i < MIN((NSUInteger)3, outFrames.count); i++) {
        NSDictionary *f = outFrames[i];
        NSString *fs = f[@"symbol"];
        [sum appendFormat:@"%@%@", sum.length ? @" | " : @"", fs.length ? fs : f[@"image"]];
    }
    if (sum.length > 360) sum = [[sum substringToIndex:360] mutableCopy];
    it[@"summary"] = sum;
    return it;
}

NSDictionary *XCGetCrashes(NSString *udid) {
    if (XCIsProtectedUDID(udid)) return @{@"ok": @NO, @"error": @"protected_udid"};
    NSArray *dirs = CrashDirsForUDID(udid);
    NSFileManager *fm = [NSFileManager defaultManager];
    NSMutableDictionary<NSString *, NSDictionary *> *byPath = [NSMutableDictionary dictionary];
    for (NSString *dir in dirs) {
        NSArray *files = [fm contentsOfDirectoryAtPath:dir error:nil] ?: @[];
        for (NSString *f in files) {
            if (![f hasSuffix:@".ips"]) continue;
            NSString *full = [[dir stringByAppendingPathComponent:f] stringByStandardizingPath];
            if (byPath[full]) continue;
            NSDictionary *attr = [fm attributesOfItemAtPath:full error:nil];
            NSDate *mt = attr[NSFileModificationDate] ?: [NSDate distantPast];
            NSNumber *sz = attr[NSFileSize] ?: @(0);
            byPath[full] = @{@"name": f, @"path": full, @"mtime": @([mt timeIntervalSince1970]), @"size": sz};
        }
    }
    NSMutableArray *items = [NSMutableArray arrayWithArray:byPath.allValues];
    [items sortUsingComparator:^NSComparisonResult(NSDictionary *a, NSDictionary *b) {
        return [b[@"mtime"] compare:a[@"mtime"]];
    }];
    NSMutableArray *out = [NSMutableArray array];
    NSUInteger n = MIN((NSUInteger)30, items.count);
    for (NSUInteger i = 0; i < n; i++) {
        NSMutableDictionary *it = [XCParseIPS(items[i][@"path"], items[i][@"name"]) mutableCopy];
        it[@"mtime"] = items[i][@"mtime"];
        it[@"size"] = items[i][@"size"];
        [out addObject:it];
    }
    return @{@"ok": @YES, @"crashes": out, @"items": out};
}

NSString * _Nullable XCCrashFileContent(NSString *udid, NSString *pathOrName) {
    if (!pathOrName.length || XCIsProtectedUDID(udid)) return nil;
    NSArray *dirs = CrashDirsForUDID(udid);
    NSMutableArray<NSString *> *candidates = [NSMutableArray array];
    if ([pathOrName hasPrefix:@"/"]) {
        [candidates addObject:[pathOrName stringByStandardizingPath]];
    } else {
        for (NSString *d in dirs) [candidates addObject:[[d stringByAppendingPathComponent:pathOrName] stringByStandardizingPath]];
    }
    NSFileManager *fm = [NSFileManager defaultManager];
    for (NSString *cand in candidates) {
        BOOL allowed = NO;
        for (NSString *d in dirs) {
            NSString *stdDir = [[d stringByStandardizingPath] stringByAppendingString:@"/"];
            if ([cand hasPrefix:stdDir]) { allowed = YES; break; }
        }
        if (!allowed) continue;
        if ([fm fileExistsAtPath:cand]) {
            return [NSString stringWithContentsOfFile:cand encoding:NSUTF8StringEncoding error:nil];
        }
    }
    return nil;
}
