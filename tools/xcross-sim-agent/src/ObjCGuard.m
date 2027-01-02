#import "ObjCGuard.h"
#import "SimCommon.h"
#import <objc/runtime.h>
#import <sys/types.h>

static NSObject *g_cachedContext = nil;

static NSObject *XCContext(void) {
    @try {
        if (g_cachedContext) return g_cachedContext;
        Class cls = NSClassFromString(@"SimServiceContext");
        if (!cls) return nil;
        NSString *devDir = [NSProcessInfo processInfo].environment[@"DEVELOPER_DIR"];
        if (!devDir.length) devDir = @"/Applications/Xcode.app/Contents/Developer";
        SEL sel = NSSelectorFromString(@"sharedServiceContextForDeveloperDir:error:");
        if (![cls respondsToSelector:sel]) return nil;
        typedef id (*Fn)(id, SEL, id, NSError **);
        NSError *err = nil;
        id ctx = ((Fn)method_getImplementation(class_getClassMethod(cls, sel)))(cls, sel, devDir, &err);
        if (ctx) g_cachedContext = ctx;
        return ctx;
    } @catch (NSException *e) {
        return nil;
    }
}

static NSObject *XCDeviceSet(void) {
    @try {
        NSObject *ctx = XCContext();
        if (!ctx) return nil;
        NSString *devPath = [NSHomeDirectory() stringByAppendingPathComponent:@"Library/Developer/CoreSimulator/Devices"];

        SEL s1 = NSSelectorFromString(@"defaultDeviceSetWithError:");
        if ([ctx respondsToSelector:s1]) {
            typedef id (*Fn1)(id, SEL, NSError **);
            NSError *err = nil;
            id r = ((Fn1)[ctx methodForSelector:s1])(ctx, s1, &err);
            if (r) return r;
        }
        SEL s2 = NSSelectorFromString(@"deviceSetWithPath:error:");
        if ([ctx respondsToSelector:s2]) {
            typedef id (*Fn2)(id, SEL, id, NSError **);
            NSError *err = nil;
            id r = ((Fn2)[ctx methodForSelector:s2])(ctx, s2, devPath, &err);
            if (r) return r;
        }
        for (NSString *name in @[@"defaultDeviceSet", @"deviceSet"]) {
            SEL s = NSSelectorFromString(name);
            if ([ctx respondsToSelector:s]) {
                typedef id (*Fn0)(id, SEL);
                id r = ((Fn0)[ctx methodForSelector:s])(ctx, s);
                if (r) return r;
            }
        }
        return nil;
    } @catch (NSException *e) {
        return nil;
    }
}

id _Nullable XCKVC(id obj, NSString *key) {
    @try {
        if (!obj) return nil;
        return [obj valueForKey:key];
    } @catch (NSException *e) {
        return nil;
    }
}

BOOL XCKVCSet(id obj, NSString *key, id _Nullable val) {
    @try {
        if (!obj) return NO;
        [obj setValue:val forKey:key];
        return YES;
    } @catch (NSException *e) {
        return NO;
    }
}

id _Nullable XCMsg0(id obj, NSString *selName) {
    @try {
        if (!obj) return nil;
        SEL sel = NSSelectorFromString(selName);
        if (![obj respondsToSelector:sel]) return nil;
        return ((id (*)(id, SEL))[obj methodForSelector:sel])(obj, sel);
    } @catch (NSException *e) {
        return nil;
    }
}

static id _Nullable XCObjCMsg1Impl(id obj, NSString *selName, id a1) {
    SEL sel = NSSelectorFromString(selName);
    if (![obj respondsToSelector:sel]) return nil;
    return ((id (*)(id, SEL, id))[obj methodForSelector:sel])(obj, sel, a1);
}

id _Nullable XCMsg1(id obj, NSString *selName, id a1) {
    @try {
        if (!obj) return nil;
        return XCObjCMsg1Impl(obj, selName, a1);
    } @catch (NSException *e) {
        return nil;
    }
}

BOOL XCInvokeVoidSel(id obj, NSString *selName) {
    @try {
        if (!obj) return NO;
        SEL sel = NSSelectorFromString(selName);
        if (![obj respondsToSelector:sel]) return NO;
        ((void (*)(id, SEL))[obj methodForSelector:sel])(obj, sel);
        return YES;
    } @catch (NSException *e) {
        return NO;
    }
}

static NSDictionary *XCDescribeDevice(id d) {
    NSUUID *u = XCKVC(d, @"UDID");
    NSString *udid = [u isKindOfClass:[NSUUID class]] ? [u UUIDString] : ([u isKindOfClass:[NSString class]] ? (NSString *)u : nil);
    if (!udid) return nil;
    NSString *name = XCKVC(d, @"name");
    NSString *stateStr = XCKVC(d, @"stateString");
    NSNumber *stateNum = XCKVC(d, @"state");
    id rt = XCKVC(d, @"runtime");
    NSString *runtimeName = rt ? XCKVC(rt, @"name") : nil;
    id dt = XCKVC(d, @"deviceType");
    NSString *dtId = dt ? XCKVC(dt, @"identifier") : nil;
    return @{
        @"udid": udid,
        @"name": name ?: @"",
        @"state": stateStr ?: @"unknown",
        @"stateNumber": stateNum ?: @0,
        @"runtimeName": runtimeName ?: @"",
        @"deviceType": dtId ?: @"",
        @"protected": @(XCIsProtectedUDID(udid)),
    };
}

NSArray<NSDictionary *> *XCListSimDevices(void) {
    NSMutableArray<NSDictionary *> *out = [NSMutableArray array];
    @try {
        NSObject *ds = XCDeviceSet();
        if (!ds) return out;
        id devices = XCKVC(ds, @"devices");
        if (![devices isKindOfClass:[NSArray class]]) return out;
        for (id d in (NSArray *)devices) {
            @try {
                NSDictionary *row = XCDescribeDevice(d);
                if (row) [out addObject:row];
            } @catch (__unused NSException *e) {}
        }
    } @catch (__unused NSException *e) {}
    return out;
}

NSObject * _Nullable XCDeviceForUDID(NSString *udid) {
    @try {
        NSObject *ds = XCDeviceSet();
        if (!ds || !udid.length) return nil;
        id devices = XCKVC(ds, @"devices");
        if (![devices isKindOfClass:[NSArray class]]) return nil;
        for (id d in (NSArray *)devices) {
            NSUUID *u = XCKVC(d, @"UDID");
            NSString *s = [u isKindOfClass:[NSUUID class]] ? [u UUIDString] : nil;
            if ([s isEqualToString:udid]) return (NSObject *)d;
        }
        return nil;
    } @catch (__unused NSException *e) {
        return nil;
    }
}

BOOL XCLaunchAppViaSimDevice(NSObject *dev, NSString *bid, NSDictionary *options, int32_t *pidOut, NSString **errOut) {
    @try {
        SEL sel = NSSelectorFromString(@"launchApplicationWithID:options:pid:error:");
        if (!dev || ![dev respondsToSelector:sel]) {
            if (errOut) *errOut = @"launchApplicationWithID:options:pid:error: not supported";
            return NO;
        }
        typedef BOOL (*Fn)(id, SEL, id, id, int32_t *, NSError **);
        int32_t pid = 0;
        NSError *err = nil;
        BOOL ok = ((Fn)[dev methodForSelector:sel])(dev, sel, bid, options ?: @{}, &pid, &err);
        if (pidOut) *pidOut = pid;
        if (!ok && errOut) *errOut = err.localizedDescription ?: @"launch failed";
        return ok;
    } @catch (NSException *e) {
        if (errOut) *errOut = e.reason ?: @"NSException in launchApplication";
        return NO;
    }
}

BOOL XCTerminateAppViaSimDevice(NSObject *dev, NSString *bid, NSString **errOut) {
    @try {
        SEL sel = NSSelectorFromString(@"terminateApplicationWithID:error:");
        if (!dev || ![dev respondsToSelector:sel]) {
            if (errOut) *errOut = @"terminateApplicationWithID:error: not supported";
            return NO;
        }
        typedef BOOL (*Fn)(id, SEL, id, NSError **);
        NSError *err = nil;
        BOOL ok = ((Fn)[dev methodForSelector:sel])(dev, sel, bid, &err);
        if (!ok && errOut) *errOut = err.localizedDescription ?: @"terminate failed";
        return ok;
    } @catch (NSException *e) {
        if (errOut) *errOut = e.reason ?: @"NSException in terminateApplication";
        return NO;
    }
}

BOOL XCOpenURLViaSimDevice(NSObject *dev, NSString *urlStr, NSString **errOut) {
    @try {
        NSURL *u = [NSURL URLWithString:urlStr];
        if (!u) return NO;
        SEL sel = NSSelectorFromString(@"openURL:error:");
        if (dev && [dev respondsToSelector:sel]) {
            typedef BOOL (*Fn)(id, SEL, id, NSError **);
            NSError *err = nil;
            BOOL ok = ((Fn)[dev methodForSelector:sel])(dev, sel, u, &err);
            if (ok) return YES;
            if (err && errOut) *errOut = err.localizedDescription;
        }
        if (errOut) *errOut = @"openURL via SimDevice unavailable";
        return NO;
    } @catch (NSException *e) {
        if (errOut) *errOut = e.reason ?: @"NSException in openURL";
        return NO;
    }
}
