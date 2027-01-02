#import <Foundation/Foundation.h>
#import <CoreFoundation/CoreFoundation.h>
#import <objc/message.h>
#import <objc/runtime.h>
#import <dlfcn.h>
#import <unistd.h>
#import <sys/time.h>
#import <sys/stat.h>
#import <fcntl.h>
#import <signal.h>
#import <errno.h>
#import <string.h>
#import <stdlib.h>
#import <stdatomic.h>
#import <sched.h>
#import <pthread.h>

#import <sys/socket.h>
#import <netinet/in.h>
#import <netinet/tcp.h>
#import <arpa/inet.h>

static FILE *gLog = NULL;
static NSString *gLogPath = nil;
static NSString *gResultPath = nil;
static id gSess = nil;
static id gGuestAppKeep = nil;
static id gTargetKeep = nil;
static NSDictionary *gJobRoot = nil;
static NSString *gStatusPath = nil;
static NSString *gOutDir = nil;
static NSString *gUdid = nil;
static NSString *gBundle = nil;
static atomic_int gHostPort = 0;
static atomic_int gReady = 0;
static atomic_int gGuestPid = 0;
static atomic_int gCapturing = 0;
static atomic_int gDoneFrames = 0;
static atomic_int gTargetFrames = 0;
static atomic_long gCapturedPresentTotal = 0;
static atomic_long gSessEvents = 0;
static atomic_long gLastSessKind = -1;
static atomic_int gDidLaunchEvent = 0;
static NSObject *gCapLock = nil;
static NSObject *gMetaLock = nil;
static double gLaunchWall = 0;
static double nowSec(void) {
    struct timeval tv;
    gettimeofday(&tv, NULL);
    return tv.tv_sec + tv.tv_usec / 1e6;
}

static void logLine(NSString *fmt, ...) {
    @autoreleasepool {
        va_list ap;
        va_start(ap, fmt);
        NSString *msg = [[NSString alloc] initWithFormat:fmt arguments:ap];
        va_end(ap);
        NSString *line = [NSString stringWithFormat:@"[%.3f] %@\n", nowSec(), msg];
        static NSObject *logLock = nil;
        if (!logLock) logLock = [NSObject new];
        @synchronized (logLock) {
            if (gLog) {
                fputs(line.UTF8String, gLog);
                fflush(gLog);
            }
        }
    }
}

static void preciseWait(double sec) {
    double end = nowSec() + sec;
    while (nowSec() < end) {
        sched_yield();
    }
}

#define MSG_ID(obj, sel) ((id(*)(id,SEL))objc_msgSend)((id)(obj), (sel))
#define MSG_ID1(obj, sel, a) ((id(*)(id,SEL,id))objc_msgSend)((id)(obj), (sel), (id)(a))
#define MSG_ID2(obj, sel, a, b) ((id(*)(id,SEL,id,id))objc_msgSend)((id)(obj), (sel), (id)(a), (id)(b))
#define MSG_BOOL(obj, sel) ((BOOL(*)(id,SEL))objc_msgSend)((id)(obj), (sel))
#define MSG_INT(obj, sel) ((long long(*)(id,SEL))objc_msgSend)((id)(obj), (sel))
#define MSG_UL(obj, sel) ((unsigned long(*)(id,SEL))objc_msgSend)((id)(obj), (sel))

static void setBool(id obj, NSString *selName, BOOL v) {
    SEL s = NSSelectorFromString(selName);
    if (obj && [obj respondsToSelector:s]) ((void(*)(id,SEL,BOOL))objc_msgSend)(obj, s, v);
}
static void setInt(id obj, NSString *selName, unsigned long v) {
    SEL s = NSSelectorFromString(selName);
    if (obj && [obj respondsToSelector:s]) ((void(*)(id,SEL,unsigned long))objc_msgSend)(obj, s, v);
}
static void setRange(id obj, NSString *selName, NSRange r) {
    SEL s = NSSelectorFromString(selName);
    if (obj && [obj respondsToSelector:s]) ((void(*)(id,SEL,NSRange))objc_msgSend)(obj, s, r);
}
static NSRange getRange(id obj, NSString *selName) {
    SEL s = NSSelectorFromString(selName);
    if (obj && [obj respondsToSelector:s]) return ((NSRange(*)(id,SEL))objc_msgSend)(obj, s);
    return NSMakeRange(NSNotFound, NSNotFound);
}
static id safeCall0(id obj, NSString *selName) {
    SEL s = NSSelectorFromString(selName);
    if (obj && [obj respondsToSelector:s]) return MSG_ID(obj, s);
    return nil;
}
static NSError *lastErr(id obj) {
    id e = safeCall0(obj, @"error");
    if ([e isKindOfClass:[NSError class]]) return (NSError *)e;
    id re = safeCall0(obj, @"resolvedError");
    if ([re isKindOfClass:[NSError class]]) return (NSError *)re;
    return nil;
}

static long ivarOff(id obj, const char *name, long fallback) {
    if (obj) {
        Ivar iv = class_getInstanceVariable(object_getClass(obj), name);
        if (iv) return (long)ivar_getOffset(iv);
    }
    return fallback;
}
static long readByteIvar(id obj, const char *name, long fallback) {
    long off = ivarOff(obj, name, fallback);
    unsigned char b = 0;
    if (obj && off >= 0) memcpy(&b, (const char *)(__bridge void *)obj + off, 1);
    return (long)b;
}
static long readIntIvar(id obj, const char *name, long fallback) {
    long off = ivarOff(obj, name, fallback);
    int v = 0;
    if (obj && off >= 0) memcpy(&v, (const char *)(__bridge void *)obj + off, 4);
    return (long)v;
}
static void *readPtrIvar(id obj, const char *name, long fallback) {
    long off = ivarOff(obj, name, fallback);
    void *p = NULL;
    if (obj && off >= 0) memcpy(&p, (const char *)(__bridge void *)obj + off, sizeof(void *));
    return p;
}

static void dumpAllIvars(id obj) {
    @autoreleasepool {
        if (!obj) return;
        NSMutableArray *lines = [NSMutableArray array];
        for (Class c = object_getClass(obj); c && c != [NSObject class]; c = class_getSuperclass(c)) {
            unsigned int cnt = 0;
            Ivar *ivs = class_copyIvarList(c, &cnt);
            NSMutableString *row = [NSMutableString stringWithFormat:@"class %s (%u): ", class_getName(c), cnt];
            for (unsigned int i = 0; i < cnt; i++) {
                const char *nm = ivar_getName(ivs[i]);
                const char *ty = ivar_getTypeEncoding(ivs[i]);
                [row appendFormat:@"%s(%s)@+%ld ", nm ? nm : "?", ty ? ty : "?", (long)ivar_getOffset(ivs[i])];
            }
            if (ivs) free(ivs);
            [lines addObject:row];
        }
        logLine(@"IVAR DUMP of %@:\n%@", [obj class], [lines componentsJoinedByString:@"\n"]);
    }
}
static id waitFuture(id fut, double timeoutSec, NSString *tag) {
    if (!fut) { logLine(@"%@ future nil", tag); return nil; }
    double t0 = nowSec();
    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    SEL nq = NSSelectorFromString(@"notifyOnQueue:handler:");
    if ([fut respondsToSelector:nq]) {
        id handler = ^{
            dispatch_semaphore_signal(sem);
        };
        ((void(*)(id,SEL,dispatch_queue_t,id))objc_msgSend)(fut, nq, dispatch_get_global_queue(0, 0), handler);
    } else {
        logLine(@"%@ future class %@ lacks notifyOnQueue:handler:", tag, [fut class]);
    }
    long wrc = dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(timeoutSec * NSEC_PER_SEC)));
    BOOL res = [fut respondsToSelector:@selector(resolved)] ? MSG_BOOL(fut, @selector(resolved)) : NO;
    id rerr = safeCall0(fut, @"resolvedError");
    id rres = safeCall0(fut, @"resolvedResult");
    BOOL bres = [fut respondsToSelector:@selector(boolResult)] ? MSG_BOOL(fut, @selector(boolResult)) : NO;
    logLine(@"%@ wait wrc=%ld after %.2fs resolved=%d boolResult=%d result=%@ err=%@", tag, wrc, nowSec() - t0, res, bres, rres, rerr);
    return fut;
}

static int runTaskTimeoutEnv(NSString *launchPath, NSArray *args, NSDictionary *extraEnv, double timeoutSec, NSString **outText, NSString **outErrText) {
    NSTask *t = [[NSTask alloc] init];
    t.launchPath = launchPath;
    t.arguments = args ?: @[];
    if (extraEnv && extraEnv.count > 0) {
        NSMutableDictionary *penv = [[[NSProcessInfo processInfo] environment] mutableCopy];
        [penv addEntriesFromDictionary:extraEnv];
        t.environment = penv;
    }
    NSPipe *op = [NSPipe pipe];
    NSPipe *ep = [NSPipe pipe];
    t.standardOutput = op;
    t.standardError = ep;
    int ofd = op.fileHandleForReading.fileDescriptor;
    int efd = ep.fileHandleForReading.fileDescriptor;
    @try {
        [t launch];
    } @catch (NSException *e) {
        logLine(@"task launch exception %@ %@", launchPath, e);
        return -1;
    }
    int flags1 = fcntl(ofd, F_GETFL, 0);
    int flags2 = fcntl(efd, F_GETFL, 0);
    if (flags1 >= 0) fcntl(ofd, F_SETFL, flags1 | O_NONBLOCK);
    if (flags2 >= 0) fcntl(efd, F_SETFL, flags2 | O_NONBLOCK);

    NSMutableData *od = [NSMutableData data];
    NSMutableData *ed = [NSMutableData data];
    char buf[16384];
    double t0 = nowSec();
    BOOL timedOut = NO;
    while (1) {
        BOOL running = t.isRunning;
        ssize_t n1 = 0, n2 = 0;
        while ((n1 = read(ofd, buf, sizeof(buf))) > 0) [od appendBytes:buf length:(NSUInteger)n1];
        while ((n2 = read(efd, buf, sizeof(buf))) > 0) [ed appendBytes:buf length:(NSUInteger)n2];
        if (!running && n1 <= 0 && n2 <= 0) {
            ssize_t m1 = read(ofd, buf, sizeof(buf));
            if (m1 > 0) [od appendBytes:buf length:(NSUInteger)m1];
            ssize_t m2 = read(efd, buf, sizeof(buf));
            if (m2 > 0) [ed appendBytes:buf length:(NSUInteger)m2];
            if (m1 <= 0 && m2 <= 0) break;
        }
        if (!timedOut && (nowSec() - t0 > timeoutSec)) {
            timedOut = YES;
            @try { [t terminate]; } @catch (...) {}
            logLine(@"task TIMEOUT after %.1fs, terminate %@ %@", timeoutSec, launchPath, args);
        }
        if (timedOut && (nowSec() - t0 > timeoutSec + 3.0)) {
            @try { kill(t.processIdentifier, SIGKILL); } @catch (...) {}
            break;
        }
        if (n1 <= 0 && n2 <= 0) usleep(5000);
    }
    @try { if (t.isRunning) [t waitUntilExit]; } @catch (...) {}
    NSString *so = [[NSString alloc] initWithData:od encoding:NSUTF8StringEncoding] ?: @"";
    NSString *se = [[NSString alloc] initWithData:ed encoding:NSUTF8StringEncoding] ?: @"";
    if (outText) *outText = so;
    if (outErrText) *outErrText = se;
    return timedOut ? -2 : t.terminationStatus;
}

static int runTaskTimeout(NSString *launchPath, NSArray *args, double timeoutSec, NSString **outText, NSString **outErrText) {
    return runTaskTimeoutEnv(launchPath, args, nil, timeoutSec, outText, outErrText);
}

static void runSimctlTimed(NSString *sub, NSString *a1, NSString *a2, double timeoutSec) {
    NSMutableArray *args = [NSMutableArray arrayWithObject:@"simctl"];
    if (sub) [args addObject:sub];
    if (a1) [args addObject:a1];
    if (a2) [args addObject:a2];
    NSString *out = nil;
    int rc = runTaskTimeout(@"/usr/bin/xcrun", args, timeoutSec, &out, nil);
    logLine(@"simctl %@ %@ %@ rc=%d out=%.300s", sub ?: @"", a1 ?: @"", a2 ?: @"", rc, out.UTF8String ?: "");
}

static NSString *getDataContainer(NSString *udid, NSString *bundle) {
    NSString *out = nil;
    int rc = runTaskTimeout(@"/usr/bin/xcrun", @[@"simctl", @"get_app_container", udid, bundle, @"data"], 15.0, &out, nil);
    NSString *s = [out stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    logLine(@"get_app_container rc=%d path=%@", rc, s);
    return rc == 0 && s.length > 0 ? s : nil;
}

static BOOL pidAlive(int pid) {
    if (pid <= 0) return NO;
    if (kill(pid, 0) == 0) return YES;
    return errno == EPERM;
}

typedef struct {
    id target;
    NSString *bundle;
    NSDictionary *env;
    NSArray *args;
    long long pid;
    BOOL ok;
    NSString *errDesc;
    dispatch_semaphore_t sem;
} SimLaunchCtx;

static long long simLaunchViaSimDevice(id target, NSString *bundle, NSDictionary *env, NSArray *args, double timeoutSec) {
    SEL ls = NSSelectorFromString(@"launchApplicationWithID:options:pid:error:");
    if (![target respondsToSelector:ls]) { logLine(@"target lacks launchApplicationWithID"); return 0; }
    NSString *envKey = @"environment";
    NSString *argsKey = @"arguments";
    void *symE = dlsym(RTLD_DEFAULT, "SimDeviceLaunchApplicationKeyEnvironment");
    void *symA = dlsym(RTLD_DEFAULT, "SimDeviceLaunchApplicationKeyArguments");
    if (symE) envKey = (__bridge NSString *)(*(void **)symE);
    if (symA) argsKey = (__bridge NSString *)(*(void **)symA);
    NSDictionary *opts = @{envKey: env ?: @{}, argsKey: args ?: @[]};
    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    __block int outPid = 0;
    __block BOOL ok = NO;
    __block NSString *errDesc = nil;
    dispatch_async(dispatch_get_global_queue(2, 0), ^{
        @autoreleasepool {
            NSError *err = nil;
            int pid = 0;
            ok = ((BOOL(*)(id,SEL,id,id,int*,NSError**))objc_msgSend)(target, ls, bundle, opts, &pid, &err);
            outPid = pid;
            errDesc = [err description];
            dispatch_semaphore_signal(sem);
        }
    });
    long wrc = dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(timeoutSec * NSEC_PER_SEC)));
    logLine(@"SimDevice launchApplicationWithID wrc=%ld ok=%d pid=%d err=%@", wrc, ok, outPid, errDesc);
    return (wrc == 0 && ok && outPid > 0) ? (long long)outPid : 0;
}

static long long simLaunchViaSimctl(NSString *udid, NSString *bundle, NSDictionary *env, NSArray *args) {
    NSMutableArray *targs = [NSMutableArray arrayWithArray:@[@"simctl", @"launch", udid, bundle]];
    for (id a in (args ?: @[])) [targs addObject:[a description]];
    NSMutableDictionary *penv = [NSMutableDictionary dictionary];
    for (id k in (env ?: @{})) {
        NSString *ks = [k description];
        id v = env[k];
        if ([v isKindOfClass:[NSString class]] || [v isKindOfClass:[NSNumber class]]) {
            penv[[@"SIMCTL_CHILD_" stringByAppendingString:ks]] = [v description];
        }
    }
    NSString *so = nil, *se = nil;
    int rc = runTaskTimeoutEnv(@"/usr/bin/xcrun", targs, penv, 25.0, &so, &se);
    logLine(@"simctl launch rc=%d out=%@ err=%@", rc, so, se);
    NSScanner *sc = [NSScanner scannerWithString:so ?: @""];
    NSInteger p = 0;
    while (![sc isAtEnd]) {
        if ([sc scanInteger:&p] && p > 0) return (long long)p;
        [sc scanUpToCharactersFromSet:[NSCharacterSet decimalDigitCharacterSet] intoString:nil];
    }
    return 0;
}

static long long countFilesAndBytes(NSString *dir, unsigned long long *outBytes, NSArray **outSample) {
    NSFileManager *fm = [NSFileManager defaultManager];
    NSArray *subs = [fm subpathsAtPath:dir] ?: @[];
    long long n = 0;
    unsigned long long total = 0;
    NSMutableArray *sample = [NSMutableArray array];
    for (NSString *s in subs) {
        NSString *full = [dir stringByAppendingPathComponent:s];
        NSDictionary *attr = [fm attributesOfItemAtPath:full error:nil];
        if ([attr[NSFileType] isEqualToString:NSFileTypeRegular]) {
            n++;
            unsigned long long sz = [attr[NSFileSize] unsignedLongLongValue];
            total += sz;
            if (sample.count < 60) [sample addObject:@{@"path": s, @"size": @(sz)}];
        }
    }
    if (outBytes) *outBytes = total;
    if (outSample) *outSample = sample;
    return n;
}
static NSDictionary *stringifyDict(NSDictionary *d) {
    NSMutableDictionary *out = [NSMutableDictionary dictionary];
    for (id k in d) {
        id v = d[k];
        NSString *ks = [k isKindOfClass:[NSString class]] ? (NSString *)k : [k description];
        if ([v isKindOfClass:[NSString class]]) out[ks] = v;
        else if ([v isKindOfClass:[NSNumber class]]) out[ks] = [v description];
        else out[ks] = [v description];
    }
    return out;
}
static void writeJsonAtomic(NSString *path, NSDictionary *obj) {
    if (!path || !obj) return;
    NSData *d = [NSJSONSerialization dataWithJSONObject:obj options:0 error:nil];
    if (!d) return;
    NSString *tmp = [path stringByAppendingFormat:@".tmp.%d", getpid()];
    if ([d writeToFile:tmp atomically:NO]) {
        rename(tmp.UTF8String, path.UTF8String);
    }
}

static NSString *sanitizedName(NSString *s) {
    NSCharacterSet *bad = [[NSCharacterSet alphanumericCharacterSet] invertedSet];
    NSArray *parts = [s componentsSeparatedByCharactersInSet:bad];
    return [parts componentsJoinedByString:@"_"];
}

static BOOL sessRunningNow(void) {
    id sess = gSess;
    if (!sess) return NO;
    BOOL running = [sess respondsToSelector:@selector(running)] ? MSG_BOOL(sess, @selector(running)) : NO;
    BOOL invalid = NO;
    if ([sess respondsToSelector:@selector(invalid)]) invalid = MSG_BOOL(sess, @selector(invalid));
    else if ([sess respondsToSelector:@selector(isInvalid)]) invalid = MSG_BOOL(sess, @selector(isInvalid));
    return running && !invalid;
}

static NSDictionary *buildStatusObj(void) {
    int gpid = atomic_load(&gGuestPid);
    BOOL ready = atomic_load(&gReady) != 0;
    BOOL sessOk = sessRunningNow();
    BOOL alive = gpid > 0 && pidAlive(gpid);
    BOOL paused = NO;
    if (alive) {
        NSString *ps = nil;
        runTaskTimeout(@"/bin/ps", @[@"-o", @"stat=", @"-p", [NSString stringWithFormat:@"%d", gpid]], 5.0, &ps, nil);
        NSString *st = [ps stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        if ([st hasPrefix:@"T"]) paused = YES;
    }
    void *curBP = gSess ? readPtrIvar(gSess, "_currentBreakpoint", 0x108) : NULL;
    if (curBP) paused = YES;

    id procObj = (NSNull *)[NSNull null];
    if (alive) {
        procObj = @{@"pid": @(gpid), @"paused": @(paused), @"traced": @NO};
    }
    BOOL injected = ready && sessOk && alive;
    long long capturedFramesTotal = atomic_load(&gCapturedPresentTotal);
    NSDictionary *helper = @{
        @"supports": @(ready),
        @"mainResponsive": @(alive && !paused),
        @"capturedFramesTotal": @(capturedFramesTotal),
        @"capturing": @(atomic_load(&gCapturing) != 0),
        @"doneFrames": @(atomic_load(&gDoneFrames)),
        @"targetFrames": @(atomic_load(&gTargetFrames)),
    };
    return @{
        @"ok": @YES,
        @"injected": @(injected),
        @"supports": @(ready),
        @"ready": @(ready),
        @"backend": @"native-dy-session",
        @"proc": procObj,
        @"guestPid": @(gpid),
        @"pid": @(getpid()),
        @"sessionRunning": @(sessOk),
        @"helper": helper,
    };
}

static void writeHostStatus(NSString *phase, NSString *errMsg) {
    NSMutableDictionary *m = [NSMutableDictionary dictionary];
    m[@"ready"] = @(atomic_load(&gReady) != 0);
    m[@"phase"] = phase ?: @"";
    m[@"port"] = @(atomic_load(&gHostPort));
    m[@"hostPid"] = @(getpid());
    m[@"guestPid"] = @(atomic_load(&gGuestPid));
    m[@"bundle"] = gBundle ?: @"";
    m[@"udid"] = gUdid ?: @"";
    m[@"capturing"] = @(atomic_load(&gCapturing) != 0);
    m[@"updatedAt"] = @(nowSec());
    if (errMsg) m[@"error"] = errMsg;
    writeJsonAtomic(gStatusPath, m);
}

static NSString *metaIndexPath(void) {
    return [gOutDir stringByAppendingPathComponent:@".xc_native_captures.json"];
}

static void appendMetaIndex(NSDictionary *entry) {
    @synchronized (gMetaLock) {
        NSString *p = metaIndexPath();
        NSData *d = [NSData dataWithContentsOfFile:p];
        NSArray *arr = d ? [NSJSONSerialization JSONObjectWithData:d options:0 error:nil] : nil;
        NSMutableArray *list = [arr isKindOfClass:[NSArray class]] ? [arr mutableCopy] : [NSMutableArray array];
        [list addObject:entry];
        NSData *out = [NSJSONSerialization dataWithJSONObject:list options:0 error:nil];
        if (out) [out writeToFile:p atomically:YES];
    }
}

static NSDictionary *doOneCapture(NSString *scopeIn, long countIn, double secondsIn, NSString *nameIn, BOOL suspendAfter, BOOL lockGraphics, BOOL resumeAfter, NSString *outDirIn) {
    NSMutableDictionary *res = [NSMutableDictionary dictionary];
    double tStart = nowSec();
    @synchronized (gCapLock) {
        atomic_store(&gCapturing, 1);
        atomic_store(&gDoneFrames, 0);
        long count = countIn;
        NSString *scope = scopeIn ?: @"frame";
        NSString *effScope = @"frame";
        if ([scope isEqualToString:@"time"]) {
            double sec = secondsIn > 0 ? secondsIn : 1.0;
            long est = (long)(sec * 30.0 + 0.5);
            if (est < 1) est = 1;
            if (est > 64) est = 64;
            count = est;
        } else {
            scope = @"frame";
            if (count < 1) count = 1;
            if (count > 64) count = 64;
        }
        atomic_store(&gTargetFrames, (int)count);

        if (!atomic_load(&gReady) || !sessRunningNow() || !pidAlive(atomic_load(&gGuestPid))) {
            atomic_store(&gCapturing, 0);
            res[@"ok"] = @NO;
            res[@"error"] = @"native session not ready or guest not running";
            return res;
        }

        id sess = gSess;
        NSString *outDir = outDirIn.length > 0 ? outDirIn : gOutDir;
        [[NSFileManager defaultManager] createDirectoryAtPath:outDir withIntermediateDirectories:YES attributes:nil error:nil];
        NSString *outDirReal = [[[NSURL fileURLWithPath:outDir] URLByResolvingSymlinksInPath] path] ?: outDir;

        NSDateFormatter *df = [[NSDateFormatter alloc] init];
        [df setDateFormat:@"yyyyMMdd_HHmmss"];
        NSString *ts = [df stringFromDate:[NSDate date]];
        NSString *baseName = sanitizedName(gBundle ?: @"app");
        NSString *name = nameIn.length > 0 ? sanitizedName(nameIn) : [NSString stringWithFormat:@"%@_%@", baseName, ts];
        NSString *tracePath = [outDirReal stringByAppendingPathComponent:[name stringByAppendingString:@".gputrace"]];
        int suffixN = 2;
        while ([[NSFileManager defaultManager] fileExistsAtPath:tracePath]) {
            name = [NSString stringWithFormat:@"%@_%d", nameIn.length > 0 ? sanitizedName(nameIn) : baseName, suffixN++];
            tracePath = [outDirReal stringByAppendingPathComponent:[name stringByAppendingString:@".gputrace"]];
        }

        @try {
            Class arcCls = NSClassFromString(@"DYCaptureArchive");
            id arc = nil;
            NSString *actualTracePath = tracePath;
            NSError *arcErr = nil;
            NSArray *opts = @[@0xa02ULL, @0x203ULL, @0x202ULL];
            for (NSNumber *opNum in opts) {
                [[NSFileManager defaultManager] removeItemAtPath:tracePath error:nil];
                arcErr = nil;
                id cand = ((id(*)(id,SEL,id,unsigned long long,NSError**))objc_msgSend)([arcCls alloc], NSSelectorFromString(@"initWithURL:options:error:"), [NSURL fileURLWithPath:tracePath], [opNum unsignedLongLongValue], &arcErr);
                if (cand) {
                    arc = cand;
                    NSString *cp = [safeCall0(cand, @"url") path];
                    if (cp.length > 0) actualTracePath = cp;
                    res[@"archiveOption"] = opNum;
                    break;
                }
            }
            if (!arc) {
                atomic_store(&gCapturing, 0);
                res[@"ok"] = @NO;
                res[@"error"] = [NSString stringWithFormat:@"DYCaptureArchive init failed: %@", arcErr];
                return res;
            }

            id cap = MSG_ID1(sess, NSSelectorFromString(@"newCaptureSessionWithArchive:"), arc);
            if (!cap) {
                atomic_store(&gCapturing, 0);
                res[@"ok"] = @NO;
                res[@"error"] = @"newCaptureSessionWithArchive returned nil";
                return res;
            }

            SEL tqSel = NSSelectorFromString(@"setTargetQueue:");
            if ([cap respondsToSelector:tqSel]) ((void(*)(id,SEL,dispatch_queue_t))objc_msgSend)(cap, tqSel, dispatch_get_global_queue(2, 0));

            typedef char *(*SandboxIssueFn)(const char *, const char *, int);
            SandboxIssueFn sbIssue = (SandboxIssueFn)dlsym(RTLD_DEFAULT, "sandbox_extension_issue_file");
            SEL sbSel = NSSelectorFromString(@"setSandboxExtension:");
            if (sbIssue && [cap respondsToSelector:sbSel]) {
                char *sbToken = sbIssue("com.apple.app-sandbox.read-write", actualTracePath.UTF8String, 0);
                if (sbToken) {
                    ((void(*)(id,SEL,id))objc_msgSend)(cap, sbSel, [NSString stringWithUTF8String:sbToken]);
                    free(sbToken);
                }
            }

            setRange(cap, @"setFrameRange:", NSMakeRange(1, 1));
            setBool(cap, @"setHarvestStateAtEnd:", YES);
            setBool(cap, @"setSuspendAfterCompletion:", suspendAfter);
            setBool(cap, @"setLockGraphicsAfterCompletion:", lockGraphics);
            setBool(cap, @"setAutomaticallyDeleteArchiveOnFailure:", NO);
            setBool(cap, @"setStoreSymbolicatorSignature:", YES);
            setInt(cap, @"setFrameLimit:", (unsigned long)count);
            res[@"frameLimit"] = @(MSG_UL(cap, NSSelectorFromString(@"frameLimit")));
            res[@"suspendAfter"] = @(suspendAfter);
            res[@"lockGraphics"] = @(lockGraphics);



            setBool(sess, @"setIncludeDriverEventsInTrace:", YES);
            SEL txSel = NSSelectorFromString(@"dispatchInTransaction:");
            if ([sess respondsToSelector:txSel]) {
                ((void(*)(id,SEL,id))objc_msgSend)(sess, txSel, ^{
                    setInt(sess, @"setTraceMode:", 1);
                    setBool(sess, @"setIncludeDriverEventsInTrace:", YES);
                });
            }

            double capT0 = nowSec();
            id afut = MSG_ID1(sess, NSSelectorFromString(@"activateCaptureSession:"), cap);
            id aw = waitFuture(afut, 60.0, @"activateCapture");
            BOOL actRes = aw && [aw respondsToSelector:@selector(resolved)] ? MSG_BOOL(aw, @selector(resolved)) : NO;
            BOOL actBool = aw && [aw respondsToSelector:@selector(boolResult)] ? MSG_BOOL(aw, @selector(boolResult)) : NO;
            BOOL capActive = MSG_BOOL(cap, NSSelectorFromString(@"active"));
            res[@"activateResolved"] = @(actRes);
            res[@"activateBoolResult"] = @(actBool);

            if (!actBool && !capActive) {
                atomic_store(&gCapturing, 0);
                res[@"ok"] = @NO;
                res[@"error"] = lastErr(cap) ? [lastErr(cap) description] : (lastErr(aw) ? [lastErr(aw) description] : @"activateCaptureSession failed");
                return res;
            }

            BOOL complete = MSG_BOOL(cap, NSSelectorFromString(@"complete"));
            double lastHb = -10.0;
            while (nowSec() - capT0 < 90.0) {
                complete = MSG_BOOL(cap, NSSelectorFromString(@"complete"));
                double el = nowSec() - capT0;
                if (el - lastHb >= 5.0) {
                    lastHb = el;
                    logLine(@"cap progress %.1fs complete=%d state=%lld active=%d", el, complete, MSG_INT(cap, NSSelectorFromString(@"state")), MSG_BOOL(cap, NSSelectorFromString(@"active")));
                }
                if (complete) break;
                atomic_store(&gDoneFrames, (int)count);
                usleep(20000);
            }
            complete = MSG_BOOL(cap, NSSelectorFromString(@"complete"));
            atomic_store(&gDoneFrames, complete ? (int)count : 0);
            double captureSec = nowSec() - capT0;

            BOOL cOk = NO;
            NSError *cErr = nil;
            id capArc = safeCall0(cap, @"archive") ?: arc;
            if ([capArc respondsToSelector:NSSelectorFromString(@"commit:")]) {
                cOk = ((BOOL(*)(id,SEL,NSError**))objc_msgSend)(capArc, NSSelectorFromString(@"commit:"), &cErr);
            }
            if (capArc != arc && [arc respondsToSelector:NSSelectorFromString(@"commit:")]) {
                NSError *e2 = nil;
                ((BOOL(*)(id,SEL,NSError**))objc_msgSend)(arc, NSSelectorFromString(@"commit:"), &e2);
            }

            if (resumeAfter) {
                BOOL running = MSG_BOOL(sess, NSSelectorFromString(@"running"));
                if (!running && [sess respondsToSelector:@selector(resume)]) {
                    logLine(@"post-capture guest not running (running=%d suspendAfter=%d), calling resume", running, suspendAfter);
                    MSG_ID(sess, @selector(resume));
                    double rt0 = nowSec();
                    while (nowSec() - rt0 < 8.0) {
                        if (MSG_BOOL(sess, NSSelectorFromString(@"running"))) break;
                        preciseWait(0.1);
                    }
                    logLine(@"post-capture resume done running=%d after %.2fs", MSG_BOOL(sess, NSSelectorFromString(@"running")), nowSec() - rt0);
                }
            }

            unsigned long long totalB = 0;
            long long nf = countFilesAndBytes(tracePath, &totalB, nil);
            double stW = nowSec();
            unsigned long long lastB = totalB;
            long long lastN = nf;
            int stable = 0;
            while (nowSec() - stW < 10.0) {
                preciseWait(0.25);
                totalB = 0;
                nf = countFilesAndBytes(tracePath, &totalB, nil);
                if (totalB == lastB && nf == lastN) {
                    stable++;
                    if (stable >= 4 && nf > 10) break;
                } else {
                    stable = 0;
                    lastB = totalB;
                    lastN = nf;
                }
            }

            if (complete) atomic_fetch_add(&gCapturedPresentTotal, count);
            NSString *capErrDesc = lastErr(cap) ? [lastErr(cap) description] : @"";
            res[@"ok"] = @(complete && cOk && nf > 10);
            res[@"complete"] = @(complete);
            res[@"commitOk"] = @(cOk);
            if (cErr) res[@"commitErr"] = [cErr description];
            if (capErrDesc.length > 0) res[@"capErr"] = capErrDesc;
            res[@"captureSec"] = @(captureSec);
            res[@"elapsedSec"] = @(nowSec() - tStart);
            res[@"path"] = tracePath;
            res[@"actualPath"] = actualTracePath ?: tracePath;
            res[@"name"] = tracePath.lastPathComponent;
            res[@"scope"] = scopeIn ?: @"frame";
            res[@"effectiveScope"] = effScope;
            res[@"count"] = @(count);
            res[@"seconds"] = @(secondsIn);
            res[@"doneFrames"] = @(atomic_load(&gDoneFrames));
            res[@"bytes"] = @(totalB);
            res[@"totalBytes"] = @(totalB);
            res[@"fileCount"] = @(nf);
            res[@"files"] = @(nf);
            res[@"sessionRunningAfter"] = @(sessRunningNow());
            res[@"guestAliveAfter"] = @(pidAlive(atomic_load(&gGuestPid)));

            if (!complete) {
                res[@"error"] = capErrDesc.length > 0 ? capErrDesc : @"capture session did not complete within timeout";
            } else if (!cOk || nf <= 10) {
                res[@"error"] = cErr ? [cErr description] : @"capture archive commit failed";
            }
            if (complete) {
                appendMetaIndex(@{
                    @"path": tracePath,
                    @"name": tracePath.lastPathComponent,
                    @"scope": scopeIn ?: @"frame",
                    @"count": @(count),
                    @"seconds": @(secondsIn),
                    @"bytes": @(totalB),
                    @"mtime": @(nowSec()),
                });
                NSDictionary *sidecar = @{
                    @"bundle": gBundle ?: @"",
                    @"udid": gUdid ?: @"",
                    @"scope": scopeIn ?: @"frame",
                    @"count": @(count),
                    @"seconds": @(secondsIn),
                    @"createdAt": [[NSDate date] description],
                    @"backend": @"native-dy-session",
                };
                NSData *sd = [NSJSONSerialization dataWithJSONObject:sidecar options:0 error:nil];
                if (sd) [sd writeToFile:[tracePath stringByAppendingString:@".xcmeta.json"] atomically:YES];
            }
        } @catch (NSException *ex) {
            res[@"ok"] = @NO;
            res[@"error"] = [ex description];
            logLine(@"capture exception: %@", ex);
        }
        atomic_store(&gCapturing, 0);
        atomic_store(&gTargetFrames, 0);
    }
    return res;
}

static NSDictionary *handleRpc(NSDictionary *req) {
    NSString *cmd = [req[@"cmd"] description] ?: @"status";
    if ([cmd isEqualToString:@"ping"] || [cmd isEqualToString:@"status"]) {
        return buildStatusObj();
    }
    if ([cmd isEqualToString:@"capture"]) {
        NSString *scope = req[@"scope"] ? [req[@"scope"] description] : @"frame";
        long count = req[@"count"] ? [req[@"count"] longValue] : 1;
        double seconds = req[@"seconds"] ? [req[@"seconds"] doubleValue] : 1.0;
        NSString *name = [req[@"name"] isKindOfClass:[NSString class]] ? req[@"name"] : nil;
        NSString *outDirIn = [req[@"outDir"] isKindOfClass:[NSString class]] ? req[@"outDir"] : nil;
        BOOL suspendAfter = req[@"suspendAfter"] ? [req[@"suspendAfter"] boolValue] : NO;
        BOOL lockGraphics = req[@"lockGraphics"] ? [req[@"lockGraphics"] boolValue] : NO;
        BOOL resumeAfter = req[@"resumeAfter"] ? [req[@"resumeAfter"] boolValue] : YES;
        return doOneCapture(scope, count, seconds, name, suspendAfter, lockGraphics, resumeAfter, outDirIn);
    }
    if ([cmd isEqualToString:@"list"]) {
        NSMutableArray *items = [NSMutableArray array];
        @synchronized (gMetaLock) {
            NSData *d = [NSData dataWithContentsOfFile:metaIndexPath()];
            NSArray *arr = d ? [NSJSONSerialization JSONObjectWithData:d options:0 error:nil] : nil;
            if ([arr isKindOfClass:[NSArray class]]) {
                for (id x in [arr reverseObjectEnumerator]) {
                    if (![x isKindOfClass:[NSDictionary class]]) continue;
                    NSString *p = x[@"path"];
                    if ([p isKindOfClass:[NSString class]] && [[NSFileManager defaultManager] fileExistsAtPath:p]) {
                        [items addObject:x];
                        if (items.count >= 50) break;
                    }
                }
            }
        }
        return @{@"ok": @YES, @"items": items};
    }
    return @{@"ok": @NO, @"error": [NSString stringWithFormat:@"unknown cmd %@", cmd]};
}

static void sendAll(int fd, const char *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
        ssize_t n = send(fd, buf + off, len - off, 0);
        if (n <= 0) {
            if (n < 0 && errno == EINTR) continue;
            break;
        }
        off += (size_t)n;
    }
}

static void *connMain(void *arg) {
    int fd = (int)(intptr_t)arg;
    int one = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    struct timeval tv = {150, 0};
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

    NSMutableData *buf = [NSMutableData data];
    char tmp[8192];
    while (1) {
        ssize_t n = recv(fd, tmp, sizeof(tmp), 0);
        if (n <= 0) break;
        [buf appendBytes:tmp length:(NSUInteger)n];
        while (1) {
            NSData *nl = [@"\n" dataUsingEncoding:NSUTF8StringEncoding];
            NSRange r = [buf rangeOfData:nl options:0 range:NSMakeRange(0, buf.length)];
            if (r.location == NSNotFound) break;
            NSData *lineD = [buf subdataWithRange:NSMakeRange(0, r.location)];
            [buf replaceBytesInRange:NSMakeRange(0, r.location + 1) withBytes:NULL length:0];
            if (lineD.length == 0) continue;

            NSDictionary *req = [NSJSONSerialization JSONObjectWithData:lineD options:0 error:nil];
            if (![req isKindOfClass:[NSDictionary class]]) {
                req = @{@"cmd": @"bad"};
            }
            NSString *cmd = [req[@"cmd"] description] ?: @"";
            @autoreleasepool {
                NSDictionary *resp = nil;
                if ([cmd isEqualToString:@"quit"]) {
                    BOOL termGuest = req[@"terminateGuest"] ? [req[@"terminateGuest"] boolValue] : NO;
                    int gpid = atomic_load(&gGuestPid);
                    resp = @{@"ok": @YES, @"bye": @YES};
                    NSData *rd = [NSJSONSerialization dataWithJSONObject:resp options:0 error:nil];
                    NSMutableData *out = [rd mutableCopy];
                    [out appendBytes:"\n" length:1];
                    sendAll(fd, out.bytes, out.length);
                    close(fd);
                    if (termGuest && gpid > 0) {
                        runSimctlTimed(@"terminate", gUdid, gBundle, 10.0);
                    }
                    logLine(@"quit received, exit");
                    _exit(0);
                    return NULL;
                }
                @try {
                    resp = handleRpc(req);
                } @catch (NSException *ex) {
                    resp = @{@"ok": @NO, @"error": [ex description]};
                }
                NSData *rd = [NSJSONSerialization dataWithJSONObject:resp options:0 error:nil];
                if (rd) {
                    NSMutableData *out = [rd mutableCopy];
                    [out appendBytes:"\n" length:1];
                    sendAll(fd, out.bytes, out.length);
                }
            }
        }
        if (buf.length > 8 * 1024 * 1024) break;
    }
    close(fd);
    return NULL;
}

static void *acceptMain(void *arg) {
    int srv = (int)(intptr_t)arg;
    while (1) {
        int fd = accept(srv, NULL, NULL);
        if (fd < 0) {
            if (errno == EINTR) continue;
            usleep(50000);
            continue;
        }
        pthread_t th;
        if (pthread_create(&th, NULL, connMain, (void *)(intptr_t)fd) == 0) pthread_detach(th);
        else close(fd);
    }
    return NULL;
}

static int startTcpServer(void) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return -1;
    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_len = sizeof(addr);
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    int wantPort = gJobRoot[@"port"] ? [gJobRoot[@"port"] intValue] : 0;
    addr.sin_port = htons((uint16_t)wantPort);
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        logLine(@"bind failed errno=%d", errno);
        close(fd);
        return -1;
    }
    if (listen(fd, 8) != 0) {
        close(fd);
        return -1;
    }
    socklen_t alen = sizeof(addr);
    getsockname(fd, (struct sockaddr *)&addr, &alen);
    atomic_store(&gHostPort, (int)ntohs(addr.sin_port));
    return fd;
}

static void *setupSessionMain(void *unused) {
    (void)unused;
    @autoreleasepool {
        NSString *udid = gUdid;
        NSString *bundle = gBundle;
        NSString *appPath = gJobRoot[@"appPath"] ?: @"";
        double minSettle = gJobRoot[@"minSettleSeconds"] ? [gJobRoot[@"minSettleSeconds"] doubleValue] : 25.0;
        double settleMax = gJobRoot[@"settleMaxSeconds"] ? [gJobRoot[@"settleMaxSeconds"] doubleValue] : 70.0;
        NSArray *launchArgs = [gJobRoot[@"launchArgs"] isKindOfClass:[NSArray class]] ? gJobRoot[@"launchArgs"] : @[];
        BOOL terminateFirst = gJobRoot[@"terminateFirst"] ? [gJobRoot[@"terminateFirst"] boolValue] : YES;

        writeHostStatus(@"settle_start", nil);
        @try {
            Class simCtxCls = NSClassFromString(@"SimServiceContext");
            id ctx = ((id(*)(Class,SEL,id,NSError**))objc_msgSend)(simCtxCls, NSSelectorFromString(@"sharedServiceContextForDeveloperDir:error:"), @"/Applications/Xcode.app/Contents/Developer", nil);
            id devSet = ((id(*)(id,SEL,NSError**))objc_msgSend)(ctx, NSSelectorFromString(@"defaultDeviceSetWithError:"), NULL);
            NSArray *devices = MSG_ID(devSet, NSSelectorFromString(@"devices"));
            id target = nil;
            for (id d in devices) {
                id u = MSG_ID(d, NSSelectorFromString(@"UDID"));
                if ([[u description] isEqualToString:udid]) { target = d; break; }
            }
            if (!target) {
                writeHostStatus(@"failed", @"SimDevice target not found");
                return NULL;
            }
            gTargetKeep = target;

            id mgr = MSG_ID(NSClassFromString(@"DYSimulatorDeviceManager"), NSSelectorFromString(@"sharedSimulatorDeviceManager"));
            id uuidStr = MSG_ID(MSG_ID(target, NSSelectorFromString(@"UDID")), NSSelectorFromString(@"UUIDString"));
            id dysim = MSG_ID2(mgr, NSSelectorFromString(@"faultDeviceForAMDIdentifier:simDevice:"), uuidStr, target);

            if (terminateFirst) {
                runSimctlTimed(@"terminate", udid, bundle, 15.0);
                runTaskTimeout(@"/usr/bin/xcrun", @[@"simctl", @"spawn", udid, @"defaults", @"delete", bundle, @"IOSCommandLine"], 15.0, nil, nil);
                preciseWait(2.0);
            }

            id guestApp = MSG_ID1(dysim, NSSelectorFromString(@"guestAppWithIdentifier:"), bundle);
            if (!guestApp && appPath.length > 0) guestApp = MSG_ID1(dysim, NSSelectorFromString(@"guestAppWithPath:"), appPath);
            if (appPath.length > 0) MSG_ID1(guestApp, NSSelectorFromString(@"setPath:"), appPath);
            MSG_ID1(guestApp, NSSelectorFromString(@"setBundleIdentifier:"), bundle);
            gGuestAppKeep = guestApp;
            setBool(guestApp, @"setShouldLoadCapture:", YES);
            setBool(guestApp, @"setShouldLoadDiagnostics:", NO);
            setBool(guestApp, @"setShouldLoadReplayer:", NO);
            SEL gaArgsSel = NSSelectorFromString(@"setArguments:");
            if (launchArgs.count > 0 && [guestApp respondsToSelector:gaArgsSel]) {
                MSG_ID1(guestApp, gaArgsSel, launchArgs);
            }
            if ([gJobRoot[@"extraEnv"] isKindOfClass:[NSDictionary class]] && [gJobRoot[@"extraEnv"] count] > 0) {
                NSMutableDictionary *envM = [[safeCall0(guestApp, @"environment") isKindOfClass:[NSDictionary class]] ? safeCall0(guestApp, @"environment") : @{} mutableCopy];
                [envM addEntriesFromDictionary:gJobRoot[@"extraEnv"]];
                SEL envSel = NSSelectorFromString(@"setEnvironment:");
                if ([guestApp respondsToSelector:envSel]) MSG_ID1(guestApp, envSel, envM);
            }

            Class sessCls = NSClassFromString(@"DYMTLGuestAppSession");
            id sess = ((id(*)(id,SEL,id,id,BOOL))objc_msgSend)([sessCls alloc], NSSelectorFromString(@"initWithGuestApp:device:deferLaunch:"), guestApp, dysim, YES);
            gSess = sess;
            setBool(sess, @"setRemainSuspendedAfterLaunch:", NO);
            id tr = safeCall0(sess, @"transport");
            if (tr) {
                setBool(tr, @"setSynchronous:", YES);
                setBool(tr, @"setPrioritizeOutgoingMessages:", YES);
            }
            setBool(sess, @"setIncludeBacktracesInTrace:", YES);
            setBool(sess, @"setIncludeDriverEventsInTrace:", YES);

            SEL sNotify = NSSelectorFromString(@"notifyOnQueue:handler:");
            if ([sess respondsToSelector:sNotify]) {
                ((void(*)(id,SEL,dispatch_queue_t,id))objc_msgSend)(sess, sNotify, dispatch_get_global_queue(0, 0), ^(NSUInteger kind, id payload){
                    (void)payload;
                    long ev = atomic_fetch_add(&gSessEvents, 1) + 1;
                    atomic_store(&gLastSessKind, (long)kind);
                    if (kind == 12) atomic_store(&gDidLaunchEvent, 1);
                    logLine(@"sess notify kind=%lu count=%ld", (unsigned long)kind, ev);
                });
            }

            writeHostStatus(@"launch_session", nil);
            id lfut = MSG_ID1(sess, NSSelectorFromString(@"launchOnTargetDeviceWithUDID:"), udid);
            id lw = waitFuture(lfut, 30.0, @"launch");
            BOOL lres = lw && [lw respondsToSelector:@selector(resolved)] ? MSG_BOOL(lw, @selector(resolved)) : NO;
            BOOL lok = lw && [lw respondsToSelector:@selector(boolResult)] ? MSG_BOOL(lw, @selector(boolResult)) : NO;
            if (!lres || !lok) {
                writeHostStatus(@"failed", lastErr(lw) ? [lastErr(lw) description] : @"launch future failed");
                return NULL;
            }

            id fld = safeCall0(sess, @"finalLaunchDictionary");
            if (!fld) {
                void *fp = readPtrIvar(sess, "_finalLaunchDictionary", 0xf8);
                if (fp) fld = (__bridge id)fp;
            }
            id finalEnv = safeCall0(sess, @"finalLaunchEnvironment");
            if (!finalEnv && [fld isKindOfClass:[NSDictionary class]]) finalEnv = fld[@"environment"];

            NSMutableDictionary *envClean = [NSMutableDictionary dictionary];
            if ([finalEnv isKindOfClass:[NSDictionary class]]) [envClean addEntriesFromDictionary:stringifyDict(finalEnv)];
            if (launchArgs.count == 0 && [fld isKindOfClass:[NSDictionary class]] && [fld[@"arguments"] isKindOfClass:[NSArray class]]) {
                launchArgs = fld[@"arguments"];
            }

            long long guestPid = simLaunchViaSimDevice(target, bundle, envClean, launchArgs, 25.0);
            if (guestPid <= 0) guestPid = simLaunchViaSimctl(udid, bundle, envClean, launchArgs);
            atomic_store(&gGuestPid, (int)guestPid);
            logLine(@"guest launched pid=%lld", guestPid);

            SEL upSel = NSSelectorFromString(@"updateRunnablePID:");
            if (guestPid > 0 && [sess respondsToSelector:upSel]) {
                ((void(*)(id,SEL,int))objc_msgSend)(sess, upSel, (int)guestPid);
            }

            double st0 = nowSec();
            gLaunchWall = st0;
            double lastResumeT = -10.0;
            int resumeCount = 0;
            BOOL readyToCapture = NO;
            while (nowSec() - st0 < settleMax) {
                double el = nowSec() - st0;
                BOOL running = [sess respondsToSelector:@selector(running)] ? MSG_BOOL(sess, @selector(running)) : NO;
                BOOL invalid = [sess respondsToSelector:@selector(invalid)] ? MSG_BOOL(sess, @selector(invalid)) : NO;
                if (![sess respondsToSelector:@selector(invalid)] && [sess respondsToSelector:@selector(isInvalid)]) invalid = MSG_BOOL(sess, @selector(isInvalid));
                long flagCA = readByteIvar(sess, "_didLaunchGuestApp", 0xca);
                long interposeSig = readByteIvar(sess, "_interposeSemaphoreSignalSent", 0xc9);
                void *curBP = readPtrIvar(sess, "_currentBreakpoint", 0x108);
                BOOL alive = pidAlive((int)guestPid);

                if (running && !invalid && (!interposeSig || curBP != NULL) && (nowSec() - lastResumeT >= 1.0)) {
                    lastResumeT = nowSec();
                    resumeCount++;
                    MSG_ID(sess, @selector(resume));
                }

                BOOL guestReadySignal = (atomic_load(&gDidLaunchEvent) != 0) || (flagCA != 0) || running;
                BOOL interposeOk = (interposeSig != 0) || (resumeCount >= 3) || (atomic_load(&gSessEvents) > 0 && flagCA != 0);
                if (running && !invalid && guestReadySignal && interposeOk && el >= minSettle) {
                    readyToCapture = YES;
                    break;
                }
                preciseWait(0.2);
            }

            logLine(@"settle done ready=%d elapsed=%.2f", readyToCapture, nowSec() - st0);
            atomic_store(&gReady, readyToCapture ? 1 : 0);
            writeHostStatus(readyToCapture ? @"ready" : @"settle_timeout", readyToCapture ? nil : @"interposer not ready within settle window");
        } @catch (NSException *ex) {
            logLine(@"setup exception %@", ex);
            writeHostStatus(@"failed", [ex description]);
        }
    }
    return NULL;
}

int main(int argc, const char *argv[]) {
    setenv("DEVELOPER_DIR", "/Applications/Xcode.app/Contents/Developer", 1);
    signal(SIGPIPE, SIG_IGN);
    @autoreleasepool {
        NSString *jobPath = argc > 1 ? [NSString stringWithUTF8String:argv[1]] : @"/tmp/xc_strict/host/job.json";
        NSData *jd = [NSData dataWithContentsOfFile:jobPath];
        NSDictionary *job = jd ? [NSJSONSerialization JSONObjectWithData:jd options:0 error:nil] : nil;
        if (!job) { fprintf(stderr, "bad job json\n"); return 2; }
        gJobRoot = job;
        gLogPath = job[@"logPath"] ?: @"/tmp/xc_strict/host/host.log";
        gStatusPath = job[@"statusPath"] ?: @"/tmp/xc_strict/host/status.json";
        gOutDir = job[@"outDir"] ?: @"/Users/fengwei/Library/XCrossSimAgent/Captures";
        gUdid = job[@"udid"];
        gBundle = job[@"bundle"];
        gCapLock = [NSObject new];
        gMetaLock = [NSObject new];

        gLog = fopen(gLogPath.UTF8String, "w");
        if (!gLog) gLog = stderr;
        NSString *errPath = [gLogPath stringByAppendingString:@".stderr"];
        int efd = open(errPath.UTF8String, O_WRONLY | O_CREAT | O_TRUNC, 0644);
        if (efd >= 0) { dup2(efd, STDERR_FILENO); if (efd != STDERR_FILENO) close(efd); }

        NSString *base = @"/Applications/Xcode.app/Contents/SharedFrameworks";
        NSString *pluginFw = @"/Applications/Xcode.app/Contents/PlugIns/GPUDebugger.ideplugin/Contents/Frameworks";
        NSArray *dylibs = @[
            @"/Library/Developer/PrivateFrameworks/CoreSimulator.framework/Versions/A/CoreSimulator",
            [base stringByAppendingPathComponent:@"GPUToolsCore.framework/Versions/A/GPUToolsCore"],
            [base stringByAppendingPathComponent:@"GLToolsCore.framework/Versions/A/GLToolsCore"],
            [base stringByAppendingPathComponent:@"GPUToolsMobileFoundation.framework/Versions/A/GPUToolsMobileFoundation"],
            [base stringByAppendingPathComponent:@"GPUToolsPlatform.framework/Versions/A/GPUToolsPlatform"],
            [base stringByAppendingPathComponent:@"MTLTools.framework/Versions/A/MTLTools"],
            [pluginFw stringByAppendingPathComponent:@"GPUToolsTransportAgents.framework/Versions/A/GPUToolsTransportAgents"],
            [base stringByAppendingPathComponent:@"GPUTools.framework/Versions/A/GPUTools"],
            [base stringByAppendingPathComponent:@"GPUToolsServices.framework/Versions/A/GPUToolsServices"],
            [base stringByAppendingPathComponent:@"MTLToolsServices.framework/Versions/A/MTLToolsServices"],
        ];
        for (NSString *p in dylibs) {
            void *h = dlopen(p.UTF8String, RTLD_NOW | RTLD_GLOBAL);
            logLine(@"dlopen %@ -> %p %@", p.lastPathComponent, h, h ? @"" : [NSString stringWithUTF8String:dlerror() ?: ""]);
        }

        int srv = startTcpServer();
        if (srv < 0) {
            writeHostStatus(@"failed", @"tcp bind failed");
            return 3;
        }
        writeHostStatus(@"starting", nil);
        pthread_t ath;
        pthread_create(&ath, NULL, acceptMain, (void *)(intptr_t)srv);
        pthread_detach(ath);

        pthread_t sth;
        pthread_create(&sth, NULL, setupSessionMain, NULL);
        pthread_detach(sth);

        logLine(@"host pid=%d listening on 127.0.0.1:%d", getpid(), atomic_load(&gHostPort));
        CFRunLoopRun();
    }
    return 0;
}

