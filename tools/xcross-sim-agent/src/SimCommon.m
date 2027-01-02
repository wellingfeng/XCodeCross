#import "SimCommon.h"
#import "ObjCGuard.h"
#import <signal.h>
#import <math.h>
#import <stdatomic.h>

NSString * const XCProtectedUDIDStr = @"9F85E5B9-C9B8-47F5-87A3-B6164FD8D5CB";

BOOL XCIsProtectedUDID(NSString *udid) {
    if (![udid isKindOfClass:[NSString class]] || !udid.length) return NO;
    return [udid caseInsensitiveCompare:XCProtectedUDIDStr] == NSOrderedSame;
}

NSString *XCDeveloperDir(void) {
    NSString *d = [NSProcessInfo processInfo].environment[@"DEVELOPER_DIR"];
    if (!d.length) d = @"/Applications/Xcode.app/Contents/Developer";
    return d;
}

@implementation XCProcResult
- (instancetype)init {
    self = [super init];
    if (self) {
        _rc = -1;
        _outData = [NSData data];
        _errData = [NSData data];
    }
    return self;
}
- (NSString *)outString { return [[NSString alloc] initWithData:self.outData encoding:NSUTF8StringEncoding] ?: @""; }
- (NSString *)errString { return [[NSString alloc] initWithData:self.errData encoding:NSUTF8StringEncoding] ?: @""; }
- (NSDictionary *)asDict {
    return @{
        @"ok": @((BOOL)(!self.timedOut && !self.launchFailed && self.rc == 0)),
        @"rc": @(self.rc),
        @"timed_out": @((BOOL)self.timedOut),
        @"stdout": [self outString] ?: @"",
        @"stderr": [self errString] ?: @"",
    };
}
@end

XCProcResult *XCRunProcess(NSString *launchPath, NSArray<NSString *> *args, NSData *stdinData, NSTimeInterval timeoutSec, BOOL sigintOnTimeout) {
    XCProcResult *res = [[XCProcResult alloc] init];
    if (timeoutSec <= 0) timeoutSec = 30;
    NSFileManager *fm = [NSFileManager defaultManager];
    NSString *tmpDir = NSTemporaryDirectory();
    NSString *tag = [NSUUID UUID].UUIDString;
    NSString *outPath = [tmpDir stringByAppendingPathComponent:[NSString stringWithFormat:@"xc_out_%@.bin", tag]];
    NSString *errPath = [tmpDir stringByAppendingPathComponent:[NSString stringWithFormat:@"xc_err_%@.bin", tag]];
    [fm createFileAtPath:outPath contents:nil attributes:nil];
    [fm createFileAtPath:errPath contents:nil attributes:nil];
    NSFileHandle *outW = [NSFileHandle fileHandleForWritingAtPath:outPath];
    NSFileHandle *errW = [NSFileHandle fileHandleForWritingAtPath:errPath];

    NSTask *task = [[NSTask alloc] init];
    task.launchPath = launchPath;
    task.arguments = args ?: @[];
    task.standardOutput = outW ?: [NSFileHandle fileHandleWithNullDevice];
    task.standardError = errW ?: [NSFileHandle fileHandleWithNullDevice];
    task.standardInput = [NSFileHandle fileHandleWithNullDevice];
    NSMutableDictionary *env = [[NSProcessInfo processInfo].environment mutableCopy];
    env[@"DEVELOPER_DIR"] = XCDeveloperDir();
    env[@"PATH"] = @"/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin";
    env[@"LANG"] = @"en_US.UTF-8";
    env[@"LC_ALL"] = @"en_US.UTF-8";
    task.environment = env;
    if ([launchPath hasPrefix:@"/"]) task.currentDirectoryURL = [NSURL fileURLWithPath:@"/tmp"];

    NSFileHandle *inWriteHandle = nil;
    NSPipe *inPipe = nil;
    if (stdinData && stdinData.length > 0) {
        inPipe = [NSPipe pipe];
        task.standardInput = inPipe;
        inWriteHandle = inPipe.fileHandleForWriting;
    }

    @try {
        [task launch];
    } @catch (NSException *e) {
        res.launchFailed = YES;
        res.errorMessage = e.reason ?: @"launch failed";
        res.rc = 127;
    }
    @try { [outW closeFile]; } @catch (__unused NSException *e) {}
    @try { [errW closeFile]; } @catch (__unused NSException *e) {}

    if (inWriteHandle) {
        @try {
            [inWriteHandle writeData:stdinData];
            [inWriteHandle closeFile];
        } @catch (__unused NSException *e) {}
    }

    NSTimeInterval deadline = [NSDate date].timeIntervalSince1970 + timeoutSec;
    if (!res.launchFailed) {
        while (task.isRunning && [NSDate date].timeIntervalSince1970 < deadline) {
            [NSThread sleepForTimeInterval:0.02];
        }
        if (task.isRunning) {
            res.timedOut = YES;
            if (sigintOnTimeout) {
                [task interrupt];
            } else {
                [task terminate];
            }
            NSTimeInterval graceEnd = [NSDate date].timeIntervalSince1970 + 3.0;
            while (task.isRunning && [NSDate date].timeIntervalSince1970 < graceEnd) {
                [NSThread sleepForTimeInterval:0.02];
            }
            if (task.isRunning) {
                kill(task.processIdentifier, SIGKILL);
                NSTimeInterval kEnd = [NSDate date].timeIntervalSince1970 + 1.0;
                while (task.isRunning && [NSDate date].timeIntervalSince1970 < kEnd) {
                    [NSThread sleepForTimeInterval:0.01];
                }
            }
        }
        if (!task.isRunning) res.rc = task.terminationStatus;
    }

    NSData *od = [NSData dataWithContentsOfFile:outPath];
    NSData *ed = [NSData dataWithContentsOfFile:errPath];
    if (od) res.outData = od;
    if (ed) res.errData = ed;
    [fm removeItemAtPath:outPath error:nil];
    [fm removeItemAtPath:errPath error:nil];
    return res;
}

XCProcResult *XCSimctl(NSArray<NSString *> *args, NSString *stdinText, NSTimeInterval timeoutSec) {
    NSString *xc = @"/usr/bin/xcrun";
    NSData *stdinData = stdinText ? [stdinText dataUsingEncoding:NSUTF8StringEncoding] : nil;
    return XCRunProcess(xc, [@[@"simctl"] arrayByAddingObjectsFromArray:args ?: @[]], stdinData, timeoutSec, NO);
}

static id XCSanitizeJSON(id obj, NSString *key) {
    if ([obj isKindOfClass:[NSDictionary class]]) {
        NSMutableDictionary *out = [NSMutableDictionary dictionaryWithCapacity:[(NSDictionary *)obj count]];
        for (id k in (NSDictionary *)obj) {
            NSString *ks = [k isKindOfClass:[NSString class]] ? (NSString *)k : [k description];
            out[ks] = XCSanitizeJSON([(NSDictionary *)obj objectForKey:k], ks) ?: [NSNull null];
        }
        return out;
    }
    if ([obj isKindOfClass:[NSArray class]]) {
        NSMutableArray *out = [NSMutableArray arrayWithCapacity:[(NSArray *)obj count]];
        for (id v in (NSArray *)obj) [out addObject:XCSanitizeJSON(v, nil) ?: [NSNull null]];
        return out;
    }
    if ([obj isKindOfClass:[NSNumber class]] && key &&
        ([key isEqualToString:@"ok"] || [key isEqualToString:@"protected"] || [key isEqualToString:@"enabled"] ||
         [key isEqualToString:@"timed_out"] || [key isEqualToString:@"wired"] || [key isEqualToString:@"missing"])) {
        return @([(NSNumber *)obj boolValue]);
    }
    return obj ?: [NSNull null];
}

NSData *XCJSONData(id obj) {
    if (!obj) obj = @{@"ok": @YES};
    id clean = XCSanitizeJSON(obj, nil);
    if (![NSJSONSerialization isValidJSONObject:clean]) {
        clean = @{@"ok": @NO, @"error": @"unserializable_object"};
    }
    return [NSJSONSerialization dataWithJSONObject:clean options:0 error:nil] ?: [NSData data];
}

id _Nullable XCJSONParse(NSData *data) {
    if (!data || !data.length) return nil;
    return [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
}

void XCLog(NSString *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    NSString *msg = [[NSString alloc] initWithFormat:fmt arguments:ap];
    va_end(ap);
    NSString *line = [NSString stringWithFormat:@"%@ %@\n", [NSDate date], msg];
    NSData *d = [line dataUsingEncoding:NSUTF8StringEncoding];
    if (d) {
        write(STDERR_FILENO, d.bytes, d.length);
    }
}

static void XCSafePerformVoid(id obj, SEL sel) {
    @try {
        if (obj && [obj respondsToSelector:sel]) {
            ((void (*)(id, SEL))[obj methodForSelector:sel])(obj, sel);
        }
    } @catch (__unused NSException *e) {}
}

BOOL XCPostDarwinNotify(id device, NSString *name) {
    @try {
        SEL sel = NSSelectorFromString(@"postDarwinNotification:error:");
        if (device && [device respondsToSelector:sel]) {
            typedef BOOL (*Fn)(id, SEL, id, NSError **);
            NSError *err = nil;
            BOOL ok = ((Fn)[device methodForSelector:sel])(device, sel, name, &err);
            return ok;
        }
    } @catch (__unused NSException *e) {}
    (void)XCSafePerformVoid;
    return NO;
}

CGFloat XCDeviceScreenScale(NSObject *dev) {
    CGFloat scale = 0.0;
    @try {
        id dt = XCKVC(dev, @"deviceType");
        for (NSString *key in @[@"mainScreenScale", @"screenScale"]) {
            @try {
                SEL sel = NSSelectorFromString(key);
                if (dt && [dt respondsToSelector:sel]) {
                    typedef double (*Fn)(id, SEL);
                    double v = ((Fn)[dt methodForSelector:sel])(dt, sel);
                    if (v >= 1.0 && v <= 4.0) { scale = (CGFloat)v; break; }
                }
                NSNumber *n = dt ? XCKVC(dt, key) : nil;
                if ([n respondsToSelector:@selector(doubleValue)]) {
                    double v = [n doubleValue];
                    if (v >= 1.0 && v <= 4.0) { scale = (CGFloat)v; break; }
                }
            } @catch (__unused NSException *e2) {}
        }
    } @catch (__unused NSException *e) {}
    if (scale < 1.0) scale = 2.0;
    return scale;
}

CGSize XCDeviceMainScreenSize(NSObject *dev) {
    CGSize sz = CGSizeMake(1206, 2622);
    @try {
        id dt = XCKVC(dev, @"deviceType");
        SEL sel = NSSelectorFromString(@"mainScreenSize");
        if (dt && [dt respondsToSelector:sel]) {
            typedef CGSize (*Fn)(id, SEL);
            sz = ((Fn)[dt methodForSelector:sel])(dt, sel);
        } else if (dev) {
            NSValue *v = XCKVC(dev, @"mainScreenSize");
            if ([v isKindOfClass:[NSValue class]]) {
                CGSize tmp;
                [v getValue:&tmp];
                if (tmp.width > 0 && tmp.height > 0) sz = tmp;
            }
        }
    } @catch (__unused NSException *e) {}
    return sz;
}


static NSLock *gOriLock = nil;
static NSMutableSet *gOriTracked = nil;
static NSMutableDictionary *gOriVals = nil;
static dispatch_once_t gOriOnce;
static atomic_bool gOriPolling = false;
static dispatch_queue_t gOriQueue = nil;
static dispatch_source_t gOriTimer = nil;

static void XCPollOneOrientation(NSString *u) {
    XCProcResult *pr = XCSimctl(@[@"spawn", u, @"defaults", @"read", @"com.apple.backboardd", @"BKDigitizerPersistentServiceProperties"], nil, 4);
    if (pr.rc != 0 || pr.timedOut) return;
    NSString *txt = pr.outString;
    NSRange kr = [txt rangeOfString:@"GraphicsOrientation"];
    if (kr.location == NSNotFound) return;
    NSString *tail = [txt substringFromIndex:kr.location + kr.length];
    NSRange eq = [tail rangeOfString:@"="];
    if (eq.location == NSNotFound) return;
    NSString *numPart = [tail substringFromIndex:eq.location + 1];
    NSScanner *sc = [NSScanner scannerWithString:numPart];
    [sc setCharactersToBeSkipped:[NSCharacterSet characterSetWithCharactersInString:@" \t\r\n;"]];
    NSInteger go = 0;
    if (![sc scanInteger:&go]) return;
    int o = (int)go;
    if (o == 3) o = 4;
    else if (o == 4) o = 3;
    if (o < 1 || o > 4) return;
    [gOriLock lock];
    gOriVals[u] = @(o);
    [gOriLock unlock];
}

static void XCEnsureOriPoller(void) {
    dispatch_once(&gOriOnce, ^{
        gOriLock = [[NSLock alloc] init];
        gOriTracked = [NSMutableSet set];
        gOriVals = [NSMutableDictionary dictionary];
        gOriQueue = dispatch_queue_create("xc.ori.poll", DISPATCH_QUEUE_SERIAL);
        gOriTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, gOriQueue);
        dispatch_source_set_timer(gOriTimer, dispatch_time(DISPATCH_TIME_NOW, 50 * NSEC_PER_MSEC), 500 * NSEC_PER_MSEC, 50 * NSEC_PER_MSEC);
        dispatch_source_set_event_handler(gOriTimer, ^{
            if (atomic_load(&gOriPolling)) return;
            atomic_store(&gOriPolling, true);
            @try {
                [gOriLock lock];
                NSArray *list = [gOriTracked allObjects];
                [gOriLock unlock];
                if (list.count) {
                    dispatch_group_t grp = dispatch_group_create();
                    for (NSString *u in list) {
                        dispatch_group_async(grp, dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
                            @autoreleasepool { XCPollOneOrientation(u); }
                        });
                    }
                    dispatch_group_wait(grp, dispatch_time(DISPATCH_TIME_NOW, 9 * NSEC_PER_SEC));
                }
            } @finally {
                atomic_store(&gOriPolling, false);
            }
        });
        dispatch_resume(gOriTimer);
    });
}

void XCRegisterOrientationTracking(NSString *udid) {
    if (!udid.length) return;
    XCEnsureOriPoller();
    [gOriLock lock];
    [gOriTracked addObject:udid];
    [gOriLock unlock];
}

void XCNoteRotationRequest(NSString *udid, int gseOrient) {
    if (!udid.length) return;
    XCEnsureOriPoller();
    [gOriLock lock];
    [gOriTracked addObject:udid];
    if (gseOrient >= 1 && gseOrient <= 4) gOriVals[udid] = @(gseOrient);
    [gOriLock unlock];
}

int XCCurrentGSEventOrient(NSString *udid) {
    if (!udid.length) return 1;
    XCEnsureOriPoller();
    [gOriLock lock];
    NSNumber *n = gOriVals[udid];
    [gOriLock unlock];
    return n ? [n intValue] : 1;
}

int XCCurrentRotateCCWQuarters(NSString *udid) {
    int o = XCCurrentGSEventOrient(udid);
    if (o == 4) return 3;
    if (o == 2) return 2;
    if (o == 3) return 1;
    return 0;
}

NSString *XCDeviceOrientationNameString(NSString *udid) {
    int o = XCCurrentGSEventOrient(udid);
    if (o == 3) return @"landscape_left";
    if (o == 4) return @"landscape_right";
    if (o == 2) return @"portrait_upside_down";
    return @"portrait";
}

NSDictionary *XCHIDBackendInfo(void) {
    static NSDictionary *cached = nil;
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        NSString *devDir = XCDeveloperDir() ?: @"/Applications/Xcode.app/Contents/Developer";
        NSString *fwPath = [devDir stringByAppendingString:@"/Library/PrivateFrameworks/CoreSimulator.framework"];
        NSBundle *bundle = [NSBundle bundleWithPath:fwPath];
        NSString *ver = [bundle.infoDictionary objectForKey:@"CFBundleVersion"] ?: @"";
        NSArray<NSString *> *parts = [ver componentsSeparatedByString:@"."];
        NSInteger major = parts.count > 0 ? [parts[0] integerValue] : 0;
        NSInteger minor = parts.count > 1 ? [parts[1] integerValue] : 0;
        BOOL dtuhiddEra = (major > 1155) || (major == 1155 && minor >= 4);
        cached = @{
            @"activeHidBackend": @"indigo",
            @"hidBackend": dtuhiddEra ? @"dtuhidd_reserved" : @"indigo",
            @"coreSimulatorVersion": ver.length ? ver : @"unknown",
            @"dtuhiddThreshold": @"1155.4",
            @"dtuhiddReserved": @(dtuhiddEra),
            @"dtuhiddValidated": @NO,
            @"dtuhiddNote": dtuhiddEra
                ? @"Xcode 27 (CoreSimulator >= 1155.4) dtuhidd transport reservation active in diagnostics; active input send path remains Indigo until dtuhidd is validated on Xcode 27 hardware."
                : @"Xcode 26.x Indigo HID path active; dtuhidd reservation hook idle.",
        };
    });
    return cached;
}
