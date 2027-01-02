#import "ToolsEngine.h"
#import "SimCommon.h"
#import "ObjCGuard.h"
#import "CaptureEngine.h"
#import "HIDInputEngine.h"
#import "LogMonitor.h"
#import "AXBridge.h"

#import <AppKit/AppKit.h>
#import <CoreGraphics/CoreGraphics.h>
#import <objc/runtime.h>
#import <ctype.h>

static NSMutableDictionary<NSString *, NSTask *> *gRecTasks = nil;
static NSLock *gRecLock = nil;

static void EnsureRecLock(void) {
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        gRecTasks = [NSMutableDictionary dictionary];
        gRecLock = [[NSLock alloc] init];
    });
}

NSString *XCRecordingPath(NSString *udid) {
    NSString *safe = [udid stringByReplacingOccurrencesOfString:@"/" withString:@"_"] ?: @"dev";
    return [NSTemporaryDirectory() stringByAppendingPathComponent:[NSString stringWithFormat:@"xc_rec_%@.mp4", safe]];
}

static NSString *NormTool(NSString *name) {
    if (![name isKindOfClass:[NSString class]]) return @"";
    NSString *s = [name lowercaseString];
    s = [s stringByReplacingOccurrencesOfString:@"_" withString:@""];
    s = [s stringByReplacingOccurrencesOfString:@"-" withString:@""];
    s = [s stringByReplacingOccurrencesOfString:@" " withString:@""];
    return s;
}

static NSString *StrParam(NSDictionary *p, NSArray<NSString *> *keys) {
    for (NSString *k in keys) {
        id v = p[k];
        if ([v isKindOfClass:[NSString class]] && [(NSString *)v length]) return v;
        if ([v isKindOfClass:[NSNumber class]]) return [v stringValue];
    }
    return nil;
}

static NSDictionary *WindowList(NSString *udid) {
    NSMutableArray *wins = [NSMutableArray array];
    pid_t simPid = 0;
    for (NSRunningApplication *app in [NSWorkspace sharedWorkspace].runningApplications) {
        if ([app.bundleIdentifier isEqualToString:@"com.apple.iphonesimulator"]) simPid = app.processIdentifier;
    }
    CFArrayRef list = CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements, kCGNullWindowID);
    if (list) {
        for (id item in (__bridge NSArray *)list) {
            if (![item isKindOfClass:[NSDictionary class]]) continue;
            NSDictionary *info = item;
            pid_t pid = [info[(__bridge NSString *)kCGWindowOwnerPID] intValue];
            NSString *owner = info[(__bridge NSString *)kCGWindowOwnerName] ?: @"";
            BOOL isSim = (simPid != 0 && pid == simPid) || [owner.lowercaseString containsString:@"simulator"];
            if (!isSim) continue;
            NSDictionary *b = info[(__bridge NSString *)kCGWindowBounds];
            double bx = b ? [b[@"X"] doubleValue] : 0;
            double by = b ? [b[@"Y"] doubleValue] : 0;
            double bw = b ? [b[@"Width"] doubleValue] : 0;
            double bh = b ? [b[@"Height"] doubleValue] : 0;
            [wins addObject:@{
                @"windowNumber": info[(__bridge NSString *)kCGWindowNumber] ?: @(0),
                @"bounds": @{@"x": @(bx), @"y": @(by), @"width": @(bw), @"height": @(bh)},
                @"name": info[(__bridge NSString *)kCGWindowName] ?: @"",
                @"ownerName": owner,
                @"pid": @(pid),
                @"layer": info[(__bridge NSString *)kCGWindowLayer] ?: @(0)
            }];
        }
        CFRelease(list);
    }
    NSRect mf = NSScreen.mainScreen ? NSScreen.mainScreen.frame : NSMakeRect(0, 0, 1920, 1080);
    double sc = NSScreen.mainScreen ? NSScreen.mainScreen.backingScaleFactor : 2.0;
    NSMutableDictionary *out = [NSMutableDictionary dictionaryWithDictionary:@{
        @"ok": @YES,
        @"windows": wins,
        @"simPid": @(simPid),
        @"mainScreen": @{@"x": @(mf.origin.x), @"y": @(mf.origin.y), @"width": @(mf.size.width), @"height": @(mf.size.height)},
        @"backingScaleFactor": @(sc)
    }];
    return out;
}

static BOOL DarwinSetState(id dev, uint64_t state, NSString *name) {
    SEL s = NSSelectorFromString(@"darwinNotificationSetState:name:error:");
    if (!dev || ![dev respondsToSelector:s]) return NO;
    NSError *err = nil;
    return ((BOOL (*)(id, SEL, uint64_t, id, NSError **))[dev methodForSelector:s])(dev, s, state, name, &err);
}

static BOOL DarwinGetState(id dev, uint64_t *outState, NSString *name) {
    SEL s = NSSelectorFromString(@"darwinNotificationGetState:name:error:");
    if (!dev || ![dev respondsToSelector:s]) return NO;
    NSError *err = nil;
    uint64_t st = 0;
    BOOL ok = ((BOOL (*)(id, SEL, uint64_t *, id, NSError **))[dev methodForSelector:s])(dev, s, &st, name, &err);
    if (ok && outState) *outState = st;
    return ok;
}

static NSDictionary *ToolFaceID(NSString *udid, NSDictionary *p) {
    NSObject *dev = XCDeviceForUDID(udid);
    if (!dev) return @{@"ok": @NO, @"error": @"device not found"};
    NSString *op = StrParam(p, @[@"op", @"action"]) ?: @"match";
    NSString *ol = op.lowercaseString;
    NSString *bio = StrParam(p, @[@"biometric", @"kind"]) ?: @"pearl";
    NSString *pfx = ([bio.lowercaseString containsString:@"finger"] || [bio.lowercaseString isEqualToString:@"touchid"])
        ? @"com.apple.BiometricKit_Sim.fingerTouch" : @"com.apple.BiometricKit_Sim.pearl";
    NSString *enrollName = @"com.apple.BiometricKit.enrollmentChanged";

    if ([ol isEqualToString:@"status"]) {
        uint64_t st = 0;
        BOOL ok = DarwinGetState(dev, &st, enrollName);
        return @{@"ok": @(ok), @"enrolled": @(st != 0), @"darwinName": enrollName};
    }
    if ([ol isEqualToString:@"enroll"] || [ol isEqualToString:@"unenroll"] ||
        [ol isEqualToString:@"toggleenroll"] || [ol isEqualToString:@"toggle"]) {
        uint64_t cur = 0;
        DarwinGetState(dev, &cur, enrollName);
        uint64_t want = cur ? 0 : 1;
        if ([ol isEqualToString:@"enroll"]) want = 1;
        else if ([ol isEqualToString:@"unenroll"]) want = 0;
        BOOL setOk = DarwinSetState(dev, want, enrollName);
        BOOL postOk = XCPostDarwinNotify(dev, enrollName);
        usleep(250000);
        uint64_t readBack = 0;
        BOOL got = DarwinGetState(dev, &readBack, enrollName);
        BOOL ok = got ? (readBack == want) : (setOk && postOk);
        return @{@"ok": @(ok), @"op": op, @"enrolled": @(got ? (readBack != 0) : (want != 0)),
                 @"enrollState": @(readBack), @"darwinOk": @(postOk), @"darwinName": enrollName};
    }
    NSString *dn = nil;
    if ([ol isEqualToString:@"match"] || [ol isEqualToString:@"success"]) {
        dn = [pfx stringByAppendingString:@".match"];
    } else if ([ol isEqualToString:@"fail"] || [ol isEqualToString:@"nomatch"] || [ol isEqualToString:@"failure"]) {
        dn = [pfx stringByAppendingString:@".nomatch"];
    } else {
        return @{@"ok": @NO, @"error": [NSString stringWithFormat:@"unknown faceid op: %@", op]};
    }
    uint64_t st = 0;
    DarwinGetState(dev, &st, enrollName);
    BOOL darwinOk = XCPostDarwinNotify(dev, dn);
    if (!darwinOk) {
        XCProcResult *sp = XCSimctl(@[@"spawn", udid, @"notify_post", dn], nil, 12);
        darwinOk = (sp.rc == 0);
    }
    return @{@"ok": @(darwinOk), @"op": op, @"enrolled": @(st != 0), @"darwinOk": @(darwinOk), @"darwinName": dn};
}

static NSDictionary *ToolWindow(NSString *udid, NSDictionary *p) {
    NSString *op = StrParam(p, @[@"op", @"action"]) ?: @"list";
    NSString *ol = op.lowercaseString;
    if ([ol isEqualToString:@"list"]) return WindowList(udid);
    if ([ol isEqualToString:@"show"] || [ol isEqualToString:@"activate"] || [ol isEqualToString:@"open"] || [ol isEqualToString:@"focus"]) {
        XCRunProcess(@"/usr/bin/open", @[@"-a", @"Simulator", @"--args", @"-CurrentDeviceUDID", udid ?: @""], nil, 15, NO);
        [NSThread sleepForTimeInterval:0.6];
        for (NSRunningApplication *app in [NSWorkspace sharedWorkspace].runningApplications) {
            if ([app.bundleIdentifier isEqualToString:@"com.apple.iphonesimulator"]) {
                [app unhide];
                [app activateWithOptions:NSApplicationActivateIgnoringOtherApps];
            }
        }
        [NSThread sleepForTimeInterval:0.3];
        return WindowList(udid);
    }
    if ([ol isEqualToString:@"hide"]) {
        for (NSRunningApplication *app in [NSWorkspace sharedWorkspace].runningApplications) {
            if ([app.bundleIdentifier isEqualToString:@"com.apple.iphonesimulator"]) [app hide];
        }
        return @{@"ok": @YES};
    }
    return @{@"ok": @NO, @"error": [NSString stringWithFormat:@"unknown window op: %@", op]};
}

static NSDictionary *ToolRecord(NSString *udid, BOOL start) {
    EnsureRecLock();
    NSString *path = XCRecordingPath(udid);
    [gRecLock lock];
    NSTask *old = gRecTasks[udid];
    if (!start) {
        if (old) {
            @try { [old interrupt]; } @catch (__unused NSException *e) {}
            NSDate *until = [NSDate dateWithTimeIntervalSinceNow:5.0];
            while (old.isRunning && [[NSDate date] compare:until] == NSOrderedAscending) {
                [NSThread sleepForTimeInterval:0.05];
            }
            if (old.isRunning) {
                @try { [old terminate]; } @catch (__unused NSException *e) {}
            }
            [gRecTasks removeObjectForKey:udid];
        }
        [gRecLock unlock];
        BOOL exists = [[NSFileManager defaultManager] fileExistsAtPath:path];
        return @{@"ok": @YES, @"path": path, @"exists": @(exists), @"wasRecording": @(old != nil)};
    }
    if (old && old.isRunning) {
        [gRecLock unlock];
        return @{@"ok": @NO, @"error": @"already recording", @"path": path};
    }
    [[NSFileManager defaultManager] removeItemAtPath:path error:nil];
    NSTask *t = [[NSTask alloc] init];
    t.launchPath = @"/usr/bin/xcrun";
    t.arguments = @[@"simctl", @"io", udid, @"recordVideo", @"--codec=h264", @"--force", path];
    t.standardOutput = [NSFileHandle fileHandleWithNullDevice];
    t.standardError = [NSFileHandle fileHandleWithNullDevice];
    t.standardInput = [NSFileHandle fileHandleWithNullDevice];
    @try {
        [t launch];
        gRecTasks[udid] = t;
    } @catch (NSException *e) {
        [gRecLock unlock];
        return @{@"ok": @NO, @"error": e.reason ?: @"record launch failed"};
    }
    [gRecLock unlock];
    return @{@"ok": @YES, @"path": path, @"pid": @(t.processIdentifier)};
}

NSDictionary *XCLifecycleBoot(NSString *udid) {
    if (XCIsProtectedUDID(udid)) return @{@"ok": @NO, @"error": @"protected_udid"};
    if (!udid.length) return @{@"ok": @NO, @"error": @"udid required"};
    NSObject *dev = XCDeviceForUDID(udid);
    BOOL needBoot = YES;
    if (dev) {
        id st = XCKVC(dev, @"state");
        if (st && [st longValue] == 3) needBoot = NO;
    }
    if (needBoot) {
        XCProcResult *br = XCSimctl(@[@"boot", udid], nil, 60);
        if (br.rc != 0) {
            NSString *es = br.errString ?: @"";
            if ([es rangeOfString:@"Unable to boot device in current state: Booted"].location == NSNotFound) {
                return br.asDict;
            }
        }
    }
    XCProcResult *bs = XCSimctl(@[@"bootstatus", udid, @"-b"], nil, 120);
    [XCFrameSource invalidateForUDID:udid];
    [XCInputEngine invalidateForUDID:udid];
    XCInvalidateLogMonitor(udid);
    return @{@"ok": @(bs.rc == 0), @"udid": udid, @"state": @"Booted", @"rc": @(bs.rc), @"stderr": bs.errString ?: @""};
}

NSDictionary *XCLifecycleShutdown(NSString *udid) {
    if (XCIsProtectedUDID(udid)) return @{@"ok": @NO, @"error": @"protected_udid"};
    if (!udid.length) return @{@"ok": @NO, @"error": @"udid required"};
    [XCFrameSource invalidateForUDID:udid];
    [XCInputEngine invalidateForUDID:udid];
    XCInvalidateLogMonitor(udid);
    XCProcResult *r = XCSimctl(@[@"shutdown", udid], nil, 45);
    return @{@"ok": @(r.rc == 0), @"udid": udid, @"rc": @(r.rc), @"stderr": r.errString ?: @""};
}

static NSDictionary *ToolLaunch(NSString *udid, NSDictionary *p) {
    NSString *bid = StrParam(p, @[@"bundleId", @"bundle_id"]);
    if (!bid.length) return @{@"ok": @NO, @"error": @"bundleId required"};
    BOOL wait = [p[@"waitForDebugger"] boolValue] || [p[@"wait_for_debugger"] boolValue];
    if (wait) {
        NSString *u = [udid copy];
        dispatch_async(dispatch_get_global_queue(DISPATCH_QUEUE_PRIORITY_DEFAULT, 0), ^{
            XCSimctl(@[@"launch", @"-w", u, bid], nil, 90);
        });
        return @{@"ok": @YES, @"waiting": @YES, @"bundleId": bid};
    }
    NSObject *dev = XCDeviceForUDID(udid);
    int32_t pid = 0;
    NSString *err = nil;
    BOOL ok = dev ? XCLaunchAppViaSimDevice(dev, bid, @{}, &pid, &err) : NO;
    if (!ok || pid <= 0) {
        XCProcResult *r = XCSimctl(@[@"launch", udid, bid], nil, 30);
        NSString *so = r.outString ?: @"";
        NSRange cr = [so rangeOfString:@":"];
        if (cr.location != NSNotFound) {
            pid = (int32_t)[[[so substringFromIndex:cr.location + 1] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]] intValue];
        }
        ok = (r.rc == 0 && pid > 0);
        if (!ok) err = r.errString;
    }
    NSMutableDictionary *out = [NSMutableDictionary dictionaryWithDictionary:@{@"ok": @(ok), @"pid": @(pid), @"bundleId": bid}];
    if (err) out[@"error"] = err;
    return out;
}

static NSDictionary *ToolSimctl(NSDictionary *p, NSString *udid) {
    NSArray *raw = p[@"args"];
    NSMutableArray<NSString *> *args = [NSMutableArray array];
    if ([raw isKindOfClass:[NSArray class]]) {
        for (id a in raw) if ([a respondsToSelector:@selector(stringValue)] || [a isKindOfClass:[NSString class]]) [args addObject:[a description]];
    }
    for (NSString *a in args) {
        if (XCIsProtectedUDID(a)) {
            NSString *sub = args.count ? args[0] : @"";
            if (![sub isEqualToString:@"list"]) {
                return @{@"ok": @NO, @"error": @"protected_udid", @"rc": @(77)};
            }
        }
    }
    XCProcResult *r = XCSimctl(args, p[@"text"] ? [p[@"text"] description] : nil, 60);
    NSMutableDictionary *d = [NSMutableDictionary dictionaryWithDictionary:r.asDict];
    if (!udid.length && args.count >= 2) d[@"device"] = args[1];
    return d;
}

NSDictionary *XCDispatchTool(NSString *toolName, NSString *udid, NSDictionary *params) {
    NSDictionary *p = [params isKindOfClass:[NSDictionary class]] ? params : @{};
    NSString *t = NormTool(toolName);
    if (!t.length) return nil;

    NSString *bodyU = StrParam(p, @[@"udid", @"device"]);
    NSString *targetU = (udid.length && ![udid isEqualToString:@"boot"] && ![udid isEqualToString:@"shutdown"]) ? udid : (bodyU ?: udid);

    if (XCIsProtectedUDID(targetU)) return @{@"ok": @NO, @"error": @"protected_udid"};
    if ([t isEqualToString:@"simctl"]) return ToolSimctl(p, targetU);

    if ([t isEqualToString:@"boot"]) return XCLifecycleBoot(targetU);
    if ([t isEqualToString:@"shutdown"]) return XCLifecycleShutdown(targetU);

    if (!targetU.length) return @{@"ok": @NO, @"error": @"udid required"};
    XCInputEngine *ie = [XCInputEngine sharedForUDID:targetU];
    NSObject *dev = XCDeviceForUDID(targetU);

    if ([t isEqualToString:@"launch"]) return ToolLaunch(targetU, p);
    if ([t isEqualToString:@"terminate"]) {
        NSString *bid = StrParam(p, @[@"bundleId", @"bundle_id"]);
        if (!bid.length) return @{@"ok": @NO, @"error": @"bundleId required"};
        NSString *err = nil;
        BOOL ok = dev ? XCTerminateAppViaSimDevice(dev, bid, &err) : NO;
        if (!ok) {
            XCProcResult *r = XCSimctl(@[@"terminate", targetU, bid], nil, 15);
            return r.asDict;
        }
        return @{@"ok": @YES, @"bundleId": bid};
    }
    if ([t isEqualToString:@"install"]) {
        NSString *path = StrParam(p, @[@"path", @"app_path", @"appPath"]);
        if (!path.length) return @{@"ok": @NO, @"error": @"path required"};
        XCProcResult *r = XCSimctl(@[@"install", targetU, path], nil, 120);
        return r.asDict;
    }
    if ([t isEqualToString:@"uninstall"]) {
        NSString *bid = StrParam(p, @[@"bundleId", @"bundle_id"]);
        if (!bid.length) return @{@"ok": @NO, @"error": @"bundleId required"};
        XCProcResult *r = XCSimctl(@[@"uninstall", targetU, bid], nil, 30);
        return r.asDict;
    }
    if ([t isEqualToString:@"rotate"]) {
        id ori = p[@"orientation"] ?: p[@"rotation"] ?: p[@"value"] ?: p[@"direction"] ?: @"landscape_right";
        return [ie rotateToOrientation:ori];
    }
    if ([t isEqualToString:@"tap"]) {
        double nx = 0.5, ny = 0.5;
        if (p[@"nx"]) nx = [p[@"nx"] doubleValue]; else if (p[@"x"]) nx = [p[@"x"] doubleValue];
        if (p[@"ny"]) ny = [p[@"ny"] doubleValue]; else if (p[@"y"]) ny = [p[@"y"] doubleValue];
        if (nx > 1.5 || ny > 1.5) {
            CGSize ms = XCDeviceMainScreenSize(dev);
            CGFloat sc = XCDeviceScreenScale(dev);
            double lw = ms.width > 900 ? ms.width / sc : ms.width;
            double lh = ms.height > 1000 ? ms.height / sc : ms.height;
            if (nx > 1.5) nx = nx / lw;
            if (ny > 1.5) ny = ny / lh;
        }
        return [ie tapAtX:nx y:ny];
    }
    if ([t isEqualToString:@"swipe"] || [t isEqualToString:@"flick"]) {
        double x1 = 0.5, y1 = 0.9, x2 = 0.5, y2 = 0.2;
        NSDictionary *from = [p[@"from"] isKindOfClass:[NSDictionary class]] ? p[@"from"] : nil;
        NSDictionary *to = [p[@"to"] isKindOfClass:[NSDictionary class]] ? p[@"to"] : nil;
        if (from) { x1 = [from[@"x"] doubleValue]; y1 = [from[@"y"] doubleValue]; }
        if (to) { x2 = [to[@"x"] doubleValue]; y2 = [to[@"y"] doubleValue]; }
        if (p[@"x1"]) x1 = [p[@"x1"] doubleValue];
        if (p[@"y1"]) y1 = [p[@"y1"] doubleValue];
        if (p[@"x2"]) x2 = [p[@"x2"] doubleValue];
        if (p[@"y2"]) y2 = [p[@"y2"] doubleValue];
        if (x1 > 1.5 || y1 > 1.5 || x2 > 1.5 || y2 > 1.5) {
            CGSize ms = XCDeviceMainScreenSize(dev);
            CGFloat sc = XCDeviceScreenScale(dev);
            double lw = ms.width > 900 ? ms.width / sc : ms.width;
            double lh = ms.height > 1000 ? ms.height / sc : ms.height;
            x1 /= lw; x2 /= lw; y1 /= lh; y2 /= lh;
        }
        double durMs = 300.0;
        if (p[@"duration_ms"]) durMs = [p[@"duration_ms"] doubleValue];
        else if (p[@"duration"]) {
            double dv = [p[@"duration"] doubleValue];
            durMs = dv < 20.0 ? dv * 1000.0 : dv;
        }
        return [ie swipeFromX1:x1 y1:y1 toX2:x2 y2:y2 durationMs:durMs edge:0];
    }

    if ([t isEqualToString:@"home"] || [t isEqualToString:@"lock"] || [t isEqualToString:@"power"] ||
        [t isEqualToString:@"sidebutton"] || [t isEqualToString:@"side"] || [t isEqualToString:@"siri"] ||
        [t isEqualToString:@"volumeup"] || [t isEqualToString:@"volumedown"] ||
        [t isEqualToString:@"app_switcher"] || [t isEqualToString:@"appswitcher"] || [t isEqualToString:@"multitask"] ||
        [t isEqualToString:@"flickhome"] || [t isEqualToString:@"swipehome"] || [t isEqualToString:@"homegesture"]) {
        NSString *btnMap = t;
        if ([t isEqualToString:@"sidebutton"]) btnMap = @"side_button";
        else if ([t isEqualToString:@"appswitcher"] || [t isEqualToString:@"multitask"]) btnMap = @"app_switcher";
        else if ([t isEqualToString:@"flickhome"]) btnMap = @"flick_home";
        else if ([t isEqualToString:@"swipehome"] || [t isEqualToString:@"homegesture"]) btnMap = @"swipe_home";
        return [ie pressButton:btnMap error:nil];
    }

    if ([t isEqualToString:@"shake"]) {
        BOOL ok = dev ? XCPostDarwinNotify(dev, @"com.apple.UIKit.SimulatorShake") : NO;
        return @{@"ok": @(ok), @"darwin": @"com.apple.UIKit.SimulatorShake"};
    }
    if ([t isEqualToString:@"memorywarning"] || [t isEqualToString:@"simulatememorywarning"]) {
        BOOL ok = dev ? XCInvokeVoidSel(dev, @"simulateMemoryWarning") : NO;
        return @{@"ok": @(ok)};
    }
    if ([t isEqualToString:@"appearance"]) {
        NSString *mode = StrParam(p, @[@"appearance", @"style", @"mode", @"value"]);
        NSMutableArray *args = [NSMutableArray arrayWithObjects:@"ui", targetU, @"appearance", nil];
        if (mode.length) [args addObject:([mode.lowercaseString containsString:@"dark"] ? @"dark" : @"light")];
        XCProcResult *r = XCSimctl(args, nil, 15);
        NSMutableDictionary *d = [NSMutableDictionary dictionaryWithDictionary:r.asDict];
        if (mode.length) d[@"appearance"] = [mode.lowercaseString containsString:@"dark"] ? @"dark" : @"light";
        return d;
    }
    if ([t isEqualToString:@"statusbar"]) {
        NSString *op = (StrParam(p, @[@"op", @"action"]) ?: @"override").lowercaseString;
        NSMutableArray *args = [NSMutableArray arrayWithObjects:@"status_bar", targetU, nil];
        if ([op isEqualToString:@"clear"]) {
            [args addObject:@"clear"];
        } else if ([op isEqualToString:@"list"]) {
            [args addObject:@"list"];
        } else {
            [args addObject:@"override"];
            NSString *time = StrParam(p, @[@"time"]) ?: @"9:41";
            [args addObjectsFromArray:@[@"--time", time]];
            if (p[@"batteryLevel"] || p[@"battery"]) {
                NSString *bl = [NSString stringWithFormat:@"%d", (int)[(p[@"batteryLevel"] ?: p[@"battery"]) doubleValue]];
                [args addObjectsFromArray:@[@"--batteryLevel", bl]];
            }
            NSDictionary *kvMap = @{
                @"batteryState": @"--batteryState", @"dataNetwork": @"--dataNetwork",
                @"wifiMode": @"--wifiMode", @"cellularMode": @"--cellularMode"
            };
            for (NSString *k in kvMap) {
                NSString *val = StrParam(p, @[k]);
                if (val.length) [args addObjectsFromArray:@[kvMap[k], val]];
            }
            NSDictionary *intMap = @{@"wifiBars": @"--wifiBars", @"cellularBars": @"--cellularBars"};
            for (NSString *k in intMap) {
                if (p[k] && [p[k] respondsToSelector:@selector(intValue)]) {
                    [args addObjectsFromArray:@[intMap[k], [NSString stringWithFormat:@"%d", [p[k] intValue]]]];
                }
            }
        }
        return XCSimctl(args, nil, 15).asDict;
    }
    if ([t isEqualToString:@"faceid"]) return ToolFaceID(targetU, p);
    if ([t isEqualToString:@"location"] || [t isEqualToString:@"gps"] || [t isEqualToString:@"setlocation"]) {
        NSString *op = (StrParam(p, @[@"op", @"action"]) ?: ([p[@"clear"] boolValue] ? @"clear" : @"set")).lowercaseString;
        if ([op isEqualToString:@"clear"]) {
            return XCSimctl(@[@"location", targetU, @"clear"], nil, 15).asDict;
        }
        if ([op isEqualToString:@"list"]) {
            return XCSimctl(@[@"location", targetU, @"list"], nil, 15).asDict;
        }
        if ([op isEqualToString:@"run"]) {
            NSString *sc = StrParam(p, @[@"scenario", @"value"]) ?: @"city_run";
            return XCSimctl(@[@"location", targetU, @"run", sc], nil, 15).asDict;
        }
        if ([op isEqualToString:@"start"]) {
            id wps = p[@"waypoints"] ?: p[@"points"];
            if (![wps isKindOfClass:[NSArray class]] || [(NSArray *)wps count] < 2) {
                return @{@"ok": @NO, @"error": @"start requires waypoints array with >=2 points"};
            }
            NSMutableArray *args = [NSMutableArray arrayWithObjects:@"location", targetU, @"start", nil];
            if (p[@"speed"]) [args addObjectsFromArray:@[@"--speed", [p[@"speed"] description]]];
            if (p[@"interval"]) [args addObjectsFromArray:@[@"--interval", [p[@"interval"] description]]];
            if (p[@"distance"]) [args addObjectsFromArray:@[@"--distance", [p[@"distance"] description]]];
            for (id wp in (NSArray *)wps) {
                if ([wp isKindOfClass:[NSString class]]) [args addObject:wp];
                else if ([wp isKindOfClass:[NSDictionary class]]) {
                    double la = [wp[@"lat"] doubleValue], lo = [wp[@"lon"] ?: wp[@"lng"] doubleValue];
                    [args addObject:[NSString stringWithFormat:@"%f,%f", la, lo]];
                }
            }
            return XCSimctl(args, nil, 15).asDict;
        }
        double lat = p[@"lat"] ? [p[@"lat"] doubleValue] : [p[@"latitude"] doubleValue];
        double lon = p[@"lon"] ? [p[@"lon"] doubleValue] : ([p[@"lng"] doubleValue] ? [p[@"lng"] doubleValue] : [p[@"longitude"] doubleValue]);
        NSString *coord = [NSString stringWithFormat:@"%f,%f", lat, lon];
        return XCSimctl(@[@"location", targetU, @"set", coord], nil, 15).asDict;
    }
    if ([t isEqualToString:@"openurl"] || [t isEqualToString:@"open"] || [t isEqualToString:@"deeplink"]) {
        NSString *url = StrParam(p, @[@"url", @"link"]);
        if (!url.length) return @{@"ok": @NO, @"error": @"url required"};
        NSString *err = nil;
        BOOL ok = dev ? XCOpenURLViaSimDevice(dev, url, &err) : NO;
        if (!ok) {
            XCProcResult *r = XCSimctl(@[@"openurl", targetU, url], nil, 20);
            return r.asDict;
        }
        return @{@"ok": @YES, @"url": url};
    }
    if ([t isEqualToString:@"push"] || [t isEqualToString:@"sendpush"] || [t isEqualToString:@"pushnotification"]) {
        NSString *bid = StrParam(p, @[@"bundleId", @"bundle_id"]);
        if (!bid.length) return @{@"ok": @NO, @"error": @"bundleId required"};
        id payload = p[@"payload"] ?: p[@"notification"] ?: p[@"json"];
        NSData *jd = nil;
        if ([payload isKindOfClass:[NSDictionary class]]) jd = XCJSONData(payload);
        else if ([payload isKindOfClass:[NSString class]]) jd = [(NSString *)payload dataUsingEncoding:NSUTF8StringEncoding];
        else jd = [NSJSONSerialization dataWithJSONObject:@{@"aps": @{@"alert": @"test"}} options:0 error:nil];
        if (jd.length > 4096) {
            return @{@"ok": @NO, @"error": @"push_payload_too_large", @"bytes": @(jd.length), @"maxBytes": @4096};
        }
        NSString *tmp = [NSTemporaryDirectory() stringByAppendingPathComponent:[NSString stringWithFormat:@"xc_push_%@.json", [NSUUID UUID].UUIDString]];
        [jd writeToFile:tmp atomically:YES];
        XCProcResult *r = XCSimctl(@[@"push", targetU, bid, tmp], nil, 20);
        [[NSFileManager defaultManager] removeItemAtPath:tmp error:nil];
        return r.asDict;
    }
    if ([t isEqualToString:@"clipboard"] || [t isEqualToString:@"pasteboard"]) {
        NSString *op = (StrParam(p, @[@"op", @"action"]) ?: (p[@"text"] ? @"set" : @"get")).lowercaseString;
        if ([op isEqualToString:@"get"] || [op isEqualToString:@"paste"] || [op isEqualToString:@"read"]) {
            XCProcResult *r = XCSimctl(@[@"pbpaste", targetU], nil, 15);
            NSString *txt = r.outString ?: @"";
            return @{@"ok": @(r.rc == 0), @"text": txt, @"value": txt, @"clipboard": txt};
        }
        NSString *txt = StrParam(p, @[@"text", @"value"]) ?: @"";
        XCProcResult *r = XCSimctl(@[@"pbcopy", targetU], txt, 15);
        return @{@"ok": @(r.rc == 0), @"text": txt, @"rc": @(r.rc)};
    }
    if ([t isEqualToString:@"keyboard"] || [t isEqualToString:@"softwarekeyboard"] || [t isEqualToString:@"togglekeyboard"]) {
        NSString *txt = StrParam(p, @[@"text"]);
        if (txt.length) return [ie handleInput:@{@"type": @"text", @"text": txt}];
        return [ie pressButton:@"software_keyboard" error:nil];
    }
    if ([t isEqualToString:@"type"] || [t isEqualToString:@"text"]) {
        NSString *txt = StrParam(p, @[@"text", @"value"]) ?: @"";
        NSDictionary *r = [ie handleInput:@{@"type": @"text", @"text": txt}];
        NSMutableDictionary *out = [NSMutableDictionary dictionaryWithDictionary:r ?: @{@"ok": @NO}];
        if ([out[@"usedPaste"] boolValue]) {
            usleep(320000);
            NSArray *promptLabels = @[@"允许粘贴", @"Allow Paste", @"粘贴", @"Paste", @"允许", @"Allow"];
            NSDictionary *pt1 = [XCAXBridge tapAlertButtonMatching:promptLabels onUDID:targetU];
            BOOL handled = [pt1[@"ok"] boolValue];
            if (!handled) {
                NSDictionary *pt2 = [XCAXBridge tapLabel:@"允许粘贴" onUDID:targetU];
                if (![pt2[@"ok"] boolValue]) pt2 = [XCAXBridge tapLabel:@"Allow Paste" onUDID:targetU];
                handled = [pt2[@"ok"] boolValue];
            }
            out[@"pastePromptHandled"] = @(handled);
        }
        return out;
    }
    if ([t isEqualToString:@"presshome"]) return [ie pressButton:@"home" error:nil];
    if ([t isEqualToString:@"presslock"] || [t isEqualToString:@"lockscreen"]) return [ie pressButton:@"lock" error:nil];
    if ([t isEqualToString:@"taplabel"]) {
        NSString *lbl = StrParam(p, @[@"label", @"text", @"name"]);
        return [XCAXBridge tapLabel:lbl onUDID:targetU];
    }
    if ([t isEqualToString:@"elementat"] || [t isEqualToString:@"elementatpoint"]) {
        double nx = p[@"x"] ? [p[@"x"] doubleValue] : (p[@"nx"] ? [p[@"nx"] doubleValue] : 0.5);
        double ny = p[@"y"] ? [p[@"y"] doubleValue] : (p[@"ny"] ? [p[@"ny"] doubleValue] : 0.5);
        return [XCAXBridge hitTestAtX:nx y:ny onUDID:targetU];
    }
    if ([t isEqualToString:@"privacy"]) {
        NSString *action = (StrParam(p, @[@"op", @"action"]) ?: @"grant").lowercaseString;
        if ([action isEqualToString:@"allow"]) action = @"grant";
        if ([action isEqualToString:@"deny"]) action = @"revoke";
        if (!([action isEqualToString:@"grant"] || [action isEqualToString:@"revoke"] || [action isEqualToString:@"reset"])) {
            return @{@"ok": @NO, @"error": [NSString stringWithFormat:@"unknown privacy action: %@", action]};
        }
        NSString *service = (StrParam(p, @[@"service", @"permission"]) ?: @"all").lowercaseString;
        NSString *bid = StrParam(p, @[@"bundleId", @"bundle_id"]);
        if (![action isEqualToString:@"reset"] && !bid.length) {
            return @{@"ok": @NO, @"error": @"bundleId required for privacy grant/revoke"};
        }
        NSMutableArray *args = [NSMutableArray arrayWithObjects:@"privacy", targetU, action, service, nil];
        if (bid.length) [args addObject:bid];
        XCProcResult *r = XCSimctl(args, nil, 30);
        NSMutableDictionary *d = [NSMutableDictionary dictionaryWithDictionary:r.asDict];
        d[@"privacyAction"] = action;
        d[@"service"] = service;
        return d;
    }
    if ([t isEqualToString:@"contentsize"] || [t isEqualToString:@"contentsizecategory"]) {
        NSString *val = StrParam(p, @[@"value", @"size", @"category", @"content_size"]);
        NSMutableArray *args = [NSMutableArray arrayWithObjects:@"ui", targetU, @"content_size", nil];
        if (val.length) {
            NSString *sv = val.lowercaseString;
            if ([sv isEqualToString:@"default"]) sv = @"large";
            sv = [sv stringByReplacingOccurrencesOfString:@"_" withString:@"-"];
            [args addObject:sv];
        }
        XCProcResult *r = XCSimctl(args, nil, 15);
        NSMutableDictionary *d = [NSMutableDictionary dictionaryWithDictionary:r.asDict];
        XCProcResult *cur = XCSimctl(@[@"ui", targetU, @"content_size"], nil, 10);
        NSString *curStr = [[cur.outString stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]] copy];
        d[@"currentContentSize"] = curStr ?: @"";
        return d;
    }
    if ([t isEqualToString:@"increasecontrast"] || [t isEqualToString:@"contrast"]) {
        id en = p[@"enabled"] ?: p[@"value"];
        if (en != nil) {
            BOOL want = [en boolValue];
            if ([en isKindOfClass:[NSString class]]) {
                NSString *s = [(NSString *)en lowercaseString];
                if ([s isEqualToString:@"enabled"] || [s isEqualToString:@"true"] || [s isEqualToString:@"on"] || [s isEqualToString:@"1"]) want = YES;
                else if ([s isEqualToString:@"disabled"] || [s isEqualToString:@"false"] || [s isEqualToString:@"off"] || [s isEqualToString:@"0"]) want = NO;
            }
            XCProcResult *r = XCSimctl(@[@"ui", targetU, @"increase_contrast", want ? @"enabled" : @"disabled"], nil, 15);
            if (r.rc != 0 && dev) {
                SEL s = NSSelectorFromString(@"setIncreaseContrastEnabled:error:");
                if ([dev respondsToSelector:s]) {
                    NSError *e = nil;
                    ((BOOL (*)(id, SEL, BOOL, NSError **))[dev methodForSelector:s])(dev, s, want, &e);
                }
            }
        }
        XCProcResult *cur = XCSimctl(@[@"ui", targetU, @"increase_contrast"], nil, 10);
        NSString *cs = [[cur.outString stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]] copy];
        long long mode = -1;
        if (dev) {
            SEL s = NSSelectorFromString(@"currentIncreaseContrastMode");
            if ([dev respondsToSelector:s]) mode = ((long long (*)(id, SEL))[dev methodForSelector:s])(dev, s);
        }
        return @{@"ok": @YES, @"enabled": @(cs.length ? [cs isEqualToString:@"enabled"] : (mode == 1)), @"current": cs ?: @""};
    }
    if ([t isEqualToString:@"hardwarekeyboard"]) {
        BOOL enabled = p[@"enabled"] ? [p[@"enabled"] boolValue] : YES;
        BOOL ok = NO;
        if (dev) {
            SEL s = NSSelectorFromString(@"setHardwareKeyboardEnabled:keyboardType:error:");
            if ([dev respondsToSelector:s]) {
                typedef BOOL (*Fn)(id, SEL, BOOL, unsigned char, NSError **);
                IMP imp = [dev methodForSelector:s];
                if (enabled) {
                    ((Fn)imp)(dev, s, NO, (unsigned char)0, nil);
                    usleep(220000);
                }
                ok = ((Fn)imp)(dev, s, enabled, (unsigned char)0, nil);
            }
        }
        return @{@"ok": @(ok), @"enabled": @(enabled)};
    }
    if ([t isEqualToString:@"backlight"]) {
        BOOL active = p[@"active"] ? [p[@"active"] boolValue] : (p[@"enabled"] ? [p[@"enabled"] boolValue] : YES);
        BOOL ok = NO;
        if (dev) {
            SEL s = NSSelectorFromString(@"setDisplayBacklightActive:error:");
            if ([dev respondsToSelector:s]) {
                NSError *err = nil;
                ok = ((BOOL (*)(id, SEL, BOOL, NSError **))[dev methodForSelector:s])(dev, s, active, &err);
                if (!ok && err) return @{@"ok": @NO, @"error": err.localizedDescription ?: @"backlight failed"};
            }
        }
        return @{@"ok": @(ok), @"active": @(active)};
    }
    if ([t isEqualToString:@"cadebug"]) {
        int idx = -1;
        id iv = p[@"option"] ?: p[@"index"];
        if ([iv isKindOfClass:[NSNumber class]]) idx = [iv intValue];
        else if ([iv isKindOfClass:[NSString class]] && [(NSString *)iv length] &&
                 isdigit([(NSString *)iv characterAtIndex:0])) idx = [iv intValue];
        if (idx < 0) {
            NSString *ivStr = [iv isKindOfClass:[NSString class]] ? (NSString *)iv : @"";
            NSString *nm = NormTool(StrParam(p, @[@"name"]) ?: ivStr);
            if ([nm isEqualToString:@"colorblended"] || [nm isEqualToString:@"debugcolorblended"]) idx = 2;
            else if ([nm isEqualToString:@"flashupdated"] || [nm isEqualToString:@"flashupdatedregions"] ||
                     [nm isEqualToString:@"debugcolorcopies"] || [nm isEqualToString:@"debugflashupdated"]) idx = 0;
        }
        if (idx < 0 || idx > 31) {
            return @{@"ok": @NO, @"error": @"unknown_cadebug_option_use_numeric_index_0_31"};
        }
        BOOL en = p[@"enabled"] != nil ? [p[@"enabled"] boolValue] : YES;
        BOOL setOk = NO;
        if (dev) {
            SEL ss = NSSelectorFromString(@"setCADebugOption:enabled:");
            SEL gs = NSSelectorFromString(@"getCADebugOption:");
            if ([dev respondsToSelector:ss]) {
                ((void (*)(id, SEL, uint32_t, BOOL))[dev methodForSelector:ss])(dev, ss, (uint32_t)idx, en);
                setOk = YES;
            }
            if (setOk && [dev respondsToSelector:gs]) {
                BOOL rb = ((BOOL (*)(id, SEL, uint32_t))[dev methodForSelector:gs])(dev, gs, (uint32_t)idx);
                return @{@"ok": @YES, @"option": @(idx), @"enabled": @(rb)};
            }
        }
        return @{@"ok": @(setOk), @"option": @(idx), @"enabled": @(en)};
    }
    if ([t isEqualToString:@"addmedia"]) {
        NSMutableArray *paths = [NSMutableArray array];
        id pv = p[@"paths"] ?: p[@"path"];
        if ([pv isKindOfClass:[NSArray class]]) {
            for (id s in (NSArray *)pv) if ([[s description] length]) [paths addObject:[s description]];
        } else if ([pv isKindOfClass:[NSString class]] && [(NSString *)pv length]) {
            [paths addObject:pv];
        }
        if (!paths.count) return @{@"ok": @NO, @"error": @"path or paths required"};
        NSMutableArray *args = [NSMutableArray arrayWithObjects:@"addmedia", targetU, nil];
        [args addObjectsFromArray:paths];
        return XCSimctl(args, nil, 60).asDict;
    }
    if ([t isEqualToString:@"keychain"]) {
        NSString *op = (StrParam(p, @[@"op", @"action"]) ?: @"reset").lowercaseString;
        if ([op isEqualToString:@"addrootcert"] || [op isEqualToString:@"add-root-cert"] || [op isEqualToString:@"add"]) {
            NSString *path = StrParam(p, @[@"path", @"cert", @"certificate"]);
            if (!path.length) return @{@"ok": @NO, @"error": @"path required"};
            BOOL ok = NO;
            if (dev) {
                SEL s = NSSelectorFromString(@"addCertificateAtURL:trustAsRoot:error:");
                if ([dev respondsToSelector:s]) {
                    NSError *err = nil;
                    ok = ((BOOL (*)(id, SEL, id, BOOL, NSError **))[dev methodForSelector:s])(dev, s, [NSURL fileURLWithPath:path], YES, &err);
                }
            }
            if (!ok) return XCSimctl(@[@"keychain", targetU, @"add-root-cert", path], nil, 20).asDict;
            return @{@"ok": @YES, @"op": @"add-root-cert", @"path": path};
        }
        if (dev) {
            SEL s = NSSelectorFromString(@"resetKeychainWithError:");
            if ([dev respondsToSelector:s]) {
                NSError *err = nil;
                BOOL ok = ((BOOL (*)(id, SEL, NSError **))[dev methodForSelector:s])(dev, s, &err);
                if (ok) return @{@"ok": @YES, @"op": @"reset"};
            }
        }
        return XCSimctl(@[@"keychain", targetU, @"reset"], nil, 20).asDict;
    }
    if ([t isEqualToString:@"key"]) {
        NSMutableDictionary *ip = [NSMutableDictionary dictionaryWithDictionary:p];
        ip[@"type"] = @"key";
        return [ie handleInput:ip];
    }
    if ([t isEqualToString:@"record"] || [t isEqualToString:@"recordstart"]) {
        return ToolRecord(targetU, YES);
    }
    if ([t isEqualToString:@"recordstop"] || [t isEqualToString:@"stoprecord"]) {
        return ToolRecord(targetU, NO);
    }
    if ([t isEqualToString:@"window"]) return ToolWindow(targetU, p);
    if ([t isEqualToString:@"screenshot"]) {
        return @{@"ok": @NO, @"missing": @YES, @"error": @"use GET /screenshot.png"};
    }
    return nil;
}
