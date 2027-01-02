#import "AXBridge.h"
#import "ObjCGuard.h"
#import "SimCommon.h"
#import "HIDInputEngine.h"

#import <CoreGraphics/CoreGraphics.h>
#import <objc/runtime.h>
#import <dlfcn.h>
#import <math.h>
#import <libproc.h>

static BOOL gAXLoaded = NO;
static id gAXDelegate = nil;
static NSLock *gTokenLock = nil;
static NSMutableDictionary *gTokenDevs = nil;
static NSLock *gFetchLock = nil;
static dispatch_queue_t gAXCallbackQueue = nil;

@interface XCAXDelegate : NSObject
@end

@implementation XCAXDelegate

- (id)accessibilityTranslationDelegateBridgeCallbackWithToken:(NSString *)token {
    return [^(id req) {
        NSObject *dev = nil;
        [gTokenLock lock];
        dev = gTokenDevs[token];
        [gTokenLock unlock];

        Class rcCls = NSClassFromString(@"AXPTranslatorResponse");
        SEL es = NSSelectorFromString(@"emptyResponse");
        id emptyResp = nil;
        if (rcCls && [rcCls respondsToSelector:es]) {
            emptyResp = ((id (*)(id, SEL))[rcCls methodForSelector:es])(rcCls, es);
        }
        if (!dev || !req) return emptyResp;
        SEL s = NSSelectorFromString(@"sendAccessibilityRequestAsync:completionQueue:completionHandler:");
        if (![dev respondsToSelector:s]) return emptyResp;

        dispatch_semaphore_t sem = dispatch_semaphore_create(0);
        __block id reply = nil;
        dispatch_queue_t q = gAXCallbackQueue ?: dispatch_get_global_queue(DISPATCH_QUEUE_PRIORITY_DEFAULT, 0);
        id cb = ^(id resp) {
            reply = resp;
            dispatch_semaphore_signal(sem);
        };
        ((void (*)(id, SEL, id, dispatch_queue_t, id))[dev methodForSelector:s])(dev, s, req, q, cb);
        long w = dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(5.0 * NSEC_PER_SEC)));
        if (w == 0 && reply) return reply;
        return emptyResp;
    } copy];
}

- (NSRect)accessibilityTranslationConvertPlatformFrameToSystem:(NSRect)rect withToken:(NSString *)token {
    return rect;
}

- (id)accessibilityTranslationRootParentWithToken:(NSString *)token {
    return nil;
}

@end

static void AXStampToken(id obj, NSString *token) {
    if (!obj || !token) return;
    @try { [obj setValue:token forKey:@"bridgeDelegateToken"]; } @catch (__unused NSException *e) {}
    @try {
        id tr = [obj valueForKey:@"translation"];
        if (tr && tr != obj) {
            @try { [tr setValue:token forKey:@"bridgeDelegateToken"]; } @catch (__unused NSException *e) {}
        }
    } @catch (__unused NSException *e) {}
}

static void AXInitOnce(void) {
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        const char *p = "/System/Library/PrivateFrameworks/AccessibilityPlatformTranslation.framework/AccessibilityPlatformTranslation";
        dlopen(p, RTLD_NOW | RTLD_GLOBAL);
        gTokenLock = [[NSLock alloc] init];
        gTokenDevs = [NSMutableDictionary dictionary];
        gFetchLock = [[NSLock alloc] init];
        gAXCallbackQueue = dispatch_queue_create("com.xcross.simagent.axcb", DISPATCH_QUEUE_SERIAL);

        Class ptCls = NSClassFromString(@"AXPTranslator");
        if (ptCls) {
            SEL ss = NSSelectorFromString(@"sharedInstance");
            if ([ptCls respondsToSelector:ss]) {
                id pt = ((id (*)(id, SEL))[ptCls methodForSelector:ss])(ptCls, ss);
                if (pt) {
                    XCAXDelegate *del = [[XCAXDelegate alloc] init];
                    @try { [pt setValue:del forKey:@"bridgeTokenDelegate"]; } @catch (__unused NSException *e) {}
                    @try { [pt setValue:@YES forKey:@"supportsDelegateTokens"]; } @catch (__unused NSException *e) {}
                    @try { [pt setValue:@YES forKey:@"accessibilityEnabled"]; } @catch (__unused NSException *e) {}
                    SEL dsel = NSSelectorFromString(@"setBridgeTokenDelegate:");
                    SEL ssel = NSSelectorFromString(@"setSupportsDelegateTokens:");
                    if ([pt respondsToSelector:dsel]) {
                        ((void (*)(id, SEL, id))[pt methodForSelector:dsel])(pt, dsel, del);
                    }
                    if ([pt respondsToSelector:ssel]) {
                        ((void (*)(id, SEL, BOOL))[pt methodForSelector:ssel])(pt, ssel, YES);
                    }
                    gAXDelegate = del;
                    gAXLoaded = YES;
                }
            }
        }
    });
}

static id AXKVC(id obj, NSString *key) {
    if (!obj || !key.length) return nil;
    @try {
        return [obj valueForKey:key];
    } @catch (__unused NSException *e) {
        return nil;
    }
}

static NSString *AXBundleIdForPid(int32_t pid) {
    if (pid <= 0) return nil;
    char pathBuf[4096];
    memset(pathBuf, 0, sizeof(pathBuf));
    if (proc_pidpath(pid, pathBuf, sizeof(pathBuf)) <= 0) return nil;
    NSString *cur = [NSString stringWithUTF8String:pathBuf];
    NSFileManager *fm = [NSFileManager defaultManager];
    for (int i = 0; i < 10 && cur.length > 1; i++) {
        if ([cur hasSuffix:@".app"]) {
            NSString *pl = [cur stringByAppendingPathComponent:@"Info.plist"];
            NSDictionary *d = [NSDictionary dictionaryWithContentsOfFile:pl];
            id bid = d[@"CFBundleIdentifier"];
            if ([bid isKindOfClass:[NSString class]] && [bid length]) return bid;
        }
        if (![fm fileExistsAtPath:cur]) break;
        cur = [cur stringByDeletingLastPathComponent];
    }
    return nil;
}

static NSString *AXStr(id obj, NSArray<NSString *> *names) {
    for (NSString *n in names) {
        id v = AXKVC(obj, n);
        if ([v isKindOfClass:[NSString class]] && [(NSString *)v length] > 0) return v;
        if ([v isKindOfClass:[NSAttributedString class]]) {
            NSString *s = [(NSAttributedString *)v string];
            if (s.length) return s;
        }
    }
    return @"";
}

static BOOL AXBool(id obj, NSString *key, BOOL defVal) {
    id v = AXKVC(obj, key);
    if ([v isKindOfClass:[NSNumber class]]) return [v boolValue];
    return defVal;
}

static NSRect AXGetFrame(id el, BOOL *okOut) {
    NSRect r = NSZeroRect;
    BOOL ok = NO;
    @try {
        id v = AXKVC(el, @"accessibilityFrame");
        if ([v isKindOfClass:[NSValue class]]) {
            r = [((NSValue *)v) rectValue];
            ok = !isnan(r.origin.x) && !isnan(r.size.width) && r.size.width >= 0;
        }
        if (!ok) {
            v = AXKVC(el, @"frame");
            if ([v isKindOfClass:[NSValue class]]) {
                r = [((NSValue *)v) rectValue];
                ok = !isnan(r.origin.x) && !isnan(r.size.width) && r.size.width >= 0;
            }
        }
    } @catch (__unused NSException *e) {
        ok = NO;
    }
    if (okOut) *okOut = ok;
    return r;
}

static void AXDivideFrames(NSMutableDictionary *node, double div) {
    if (![node isKindOfClass:[NSMutableDictionary class]] || div <= 0.0001) return;
    NSMutableDictionary *f = node[@"frame"];
    if ([f isKindOfClass:[NSMutableDictionary class]]) {
        double fx = [f[@"x"] doubleValue] / div, fy = [f[@"y"] doubleValue] / div;
        double fw = [f[@"width"] doubleValue] / div, fh = [f[@"height"] doubleValue] / div;
        f[@"x"] = @(fx); f[@"y"] = @(fy); f[@"width"] = @(fw); f[@"height"] = @(fh);
        node[@"x"] = @(fx); node[@"y"] = @(fy);
        node[@"w"] = @(fw); node[@"h"] = @(fh);
        node[@"width"] = @(fw); node[@"height"] = @(fh);
    }
    NSArray *ch = node[@"children"];
    if ([ch isKindOfClass:[NSArray class]]) {
        for (id c in ch) AXDivideFrames(c, div);
    }
}

static NSMutableDictionary *AXSer(id el, NSString *udidTok, int depth, NSInteger *budget, NSMutableSet *visited) {
    if (!el || depth > 50 || *budget <= 0) return nil;
    NSValue *ptrKey = [NSValue valueWithPointer:(__bridge const void *)(el)];
    if ([visited containsObject:ptrKey]) return nil;
    [visited addObject:ptrKey];

    AXStampToken(el, udidTok);
    (*budget)--;

    NSString *label = AXStr(el, @[@"accessibilityLabel"]);
    NSString *ident = AXStr(el, @[@"accessibilityIdentifier"]);
    NSString *val = AXStr(el, @[@"accessibilityValue"]);
    NSString *rawRole = AXStr(el, @[@"accessibilityRole"]);
    NSString *typeRole = rawRole;
    if ([typeRole hasPrefix:@"AX"] && typeRole.length > 2) typeRole = [typeRole substringFromIndex:2];
    NSString *roleDesc = AXStr(el, @[@"accessibilityRoleDescription"]);
    BOOL enabled = AXBool(el, @"accessibilityEnabled", YES);

    BOOL hasF = NO;
    NSRect r = AXGetFrame(el, &hasF);
    double fx = hasF ? r.origin.x : 0, fy = hasF ? r.origin.y : 0;
    double fw = hasF ? r.size.width : 0, fh = hasF ? r.size.height : 0;

    NSMutableDictionary *out = [NSMutableDictionary dictionary];
    out[@"label"] = label;
    out[@"accessibilityLabel"] = label;
    out[@"identifier"] = ident;
    out[@"accessibilityIdentifier"] = ident;
    out[@"AXLabel"] = label.length ? label : [NSNull null];
    out[@"AXUniqueId"] = ident.length ? ident : [NSNull null];
    out[@"AXValue"] = val.length ? val : [NSNull null];
    out[@"value"] = val;
    out[@"role"] = typeRole.length ? typeRole : rawRole;
    out[@"type"] = typeRole;
    out[@"role_description"] = roleDesc;
    out[@"enabled"] = @(enabled);
    out[@"frame"] = [NSMutableDictionary dictionaryWithDictionary:@{
        @"x": @(fx), @"y": @(fy), @"width": @(fw), @"height": @(fh)
    }];
    out[@"x"] = @(fx); out[@"y"] = @(fy); out[@"w"] = @(fw); out[@"h"] = @(fh);
    out[@"width"] = @(fw); out[@"height"] = @(fh);

    NSMutableArray *children = [NSMutableArray array];
    id ch = AXKVC(el, @"accessibilityChildren");
    if (![ch isKindOfClass:[NSArray class]] || [(NSArray *)ch count] == 0) {
        id ch2 = AXKVC(el, @"accessibilityVisibleChildren");
        if ([ch2 isKindOfClass:[NSArray class]] && [(NSArray *)ch2 count] > 0) ch = ch2;
    }
    if ([ch isKindOfClass:[NSArray class]]) {
        for (id c in (NSArray *)ch) {
            if (*budget <= 0) break;
            NSMutableDictionary *cd = AXSer(c, udidTok, depth + 1, budget, visited);
            if (cd) [children addObject:cd];
        }
    }
    out[@"children"] = children;
    return out;
}

static id AXFrontmost(id pt, NSString *token) {
    SEL fsel = NSSelectorFromString(@"frontmostApplicationWithDisplayId:bridgeDelegateToken:");
    if (![pt respondsToSelector:fsel]) return nil;
    return ((id (*)(id, SEL, uint32_t, id))[pt methodForSelector:fsel])(pt, fsel, 0, token);
}

static id AXObjectAtPoint(id pt, CGPoint point, NSString *token) {
    SEL s = NSSelectorFromString(@"objectAtPoint:displayId:bridgeDelegateToken:");
    if (![pt respondsToSelector:s]) return nil;
    return ((id (*)(id, SEL, CGPoint, uint32_t, id))[pt methodForSelector:s])(pt, s, point, 0, token);
}

static id AXMacElement(id pt, id translation, NSString *token) {
    if (!translation) return nil;
    AXStampToken(translation, token);
    SEL ms = NSSelectorFromString(@"macPlatformElementFromTranslation:");
    if (![pt respondsToSelector:ms]) return nil;
    id el = ((id (*)(id, SEL, id))[pt methodForSelector:ms])(pt, ms, translation);
    if (el) AXStampToken(el, token);
    return el;
}

static void AXCollectKeys(NSDictionary *node, NSMutableSet *keys, NSMutableArray *rects) {
    if (![node isKindOfClass:[NSDictionary class]]) return;
    NSString *lb = node[@"label"];
    NSDictionary *f = node[@"frame"];
    if (lb.length && f) {
        NSString *k = [NSString stringWithFormat:@"%@|%d|%d", lb, (int)[f[@"x"] doubleValue], (int)[f[@"y"] doubleValue]];
        [keys addObject:k];
    }
    if (f) {
        double fw = [f[@"width"] doubleValue], fh = [f[@"height"] doubleValue];
        if (fw > 0.5 && fh > 0.5) {
            [rects addObject:[NSValue valueWithRect:NSMakeRect([f[@"x"] doubleValue], [f[@"y"] doubleValue], fw, fh)]];
        }
    }
    NSArray *ch = node[@"children"];
    if ([ch isKindOfClass:[NSArray class]]) for (id c in ch) AXCollectKeys(c, keys, rects);
}

static NSUInteger AXCountNewKeys(NSDictionary *node, NSMutableSet *allKeys) {
    NSMutableSet *local = [NSMutableSet set];
    NSMutableArray *tmp = [NSMutableArray array];
    AXCollectKeys(node, local, tmp);
    NSUInteger n = 0;
    for (NSString *k in local) if (![allKeys containsObject:k]) n++;
    return n;
}

static NSArray *AXGridDiscover(id pt, NSString *token, NSRect bounds, int32_t expectedPid, NSMutableDictionary *root, NSMutableSet *visited, NSInteger *budget) {
    if (bounds.size.width < 50 || bounds.size.height < 50 || !budget || *budget <= 0) return @[];
    NSMutableArray *dictRects = [NSMutableArray array];
    NSMutableSet *allKeys = [NSMutableSet set];
    AXCollectKeys(root, allKeys, dictRects);

    const CGFloat step = 30.0;
    NSUInteger pointBudget = 380;
    NSMutableArray *newChildren = [NSMutableArray array];
    NSMutableSet *seenPtrs = [NSMutableSet setWithSet:visited];

    for (CGFloat y = NSMinY(bounds) + step * 0.5; y < NSMaxY(bounds) - 4 && pointBudget > 0; y += step) {
        for (CGFloat x = NSMinX(bounds) + step * 0.5; x < NSMaxX(bounds) - 4 && pointBudget > 0; x += step) {
            NSPoint ptPos = NSMakePoint(x, y);
            BOOL covered = NO;
            for (NSValue *rv in dictRects) {
                NSRect r = [rv rectValue];
                if (NSPointInRect(ptPos, NSInsetRect(r, -1, -1)) && r.size.width < 280 && r.size.height < 96) {
                    covered = YES; break;
                }
            }
            if (covered) continue;

            pointBudget--;
            id translation = AXObjectAtPoint(pt, ptPos, token);
            if (!translation) continue;
            AXStampToken(translation, token);
            NSNumber *tpid = AXKVC(translation, @"pid");
            if ([tpid isKindOfClass:[NSNumber class]] && [tpid intValue] > 0 && expectedPid > 0 && [tpid intValue] != expectedPid) {
                continue;
            }

            id el = AXMacElement(pt, translation, token);
            if (!el) continue;
            NSValue *ePtr = [NSValue valueWithPointer:(__bridge const void *)(el)];
            if ([seenPtrs containsObject:ePtr]) continue;
            [seenPtrs addObject:ePtr];

            BOOL okF = NO;
            NSRect fr = AXGetFrame(el, &okF);
            if (!okF || fr.size.width <= 1.0 || fr.size.height <= 1.0) continue;
            if (!NSIntersectsRect(fr, bounds)) continue;
            NSPoint center = NSMakePoint(NSMidX(fr), NSMidY(fr));
            if (!NSPointInRect(center, NSInsetRect(bounds, -2, -2))) continue;
            if (fabs(fr.size.width - bounds.size.width) < 1.5 && fabs(fr.size.height - bounds.size.height) < 1.5) continue;

            BOOL alreadyHave = NO;
            for (NSValue *rv in dictRects) {
                NSRect kr = [rv rectValue];
                if (fabs(kr.origin.x - fr.origin.x) < 1.5 && fabs(kr.origin.y - fr.origin.y) < 1.5 &&
                    fabs(kr.size.width - fr.size.width) < 1.5 && fabs(kr.size.height - fr.size.height) < 1.5) {
                    alreadyHave = YES; break;
                }
            }
            if (alreadyHave) continue;

            NSMutableDictionary *d = AXSer(el, token, 0, budget, seenPtrs);
            if (!d) continue;
            if (AXCountNewKeys(d, allKeys) == 0) continue;
            AXCollectKeys(d, allKeys, dictRects);
            [newChildren addObject:d];
        }
    }
    return newChildren;
}

@implementation XCAXBridge

+ (NSDictionary *)_treeInner:(NSString *)udid attempt:(int)attempt {
    NSObject *dev = XCDeviceForUDID(udid);
    if (!dev) return @{@"ok": @NO, @"error": @"device not found", @"elements": @[]};

    Class ptCls = NSClassFromString(@"AXPTranslator");
    if (!ptCls) return @{@"ok": @NO, @"error": @"AXPTranslator class missing", @"elements": @[]};
    SEL ss = NSSelectorFromString(@"sharedInstance");
    id pt = [ptCls respondsToSelector:ss] ? ((id (*)(id, SEL))[ptCls methodForSelector:ss])(ptCls, ss) : nil;
    if (!pt) return @{@"ok": @NO, @"error": @"AXPTranslator sharedInstance nil", @"elements": @[]};

    NSString *token = [NSUUID UUID].UUIDString;
    [gTokenLock lock];
    gTokenDevs[token] = dev;
    [gTokenLock unlock];

    @try {
        id translation = AXFrontmost(pt, token);
        if (!translation) {
            return @{@"ok": @NO, @"error": @"frontmostApplication translation nil", @"elements": @[]};
        }
        AXStampToken(translation, token);

        int32_t initPid = 0;
        NSNumber *pidNum = AXKVC(translation, @"pid");
        if ([pidNum isKindOfClass:[NSNumber class]]) initPid = [pidNum intValue];

        id rootEl = AXMacElement(pt, translation, token);
        if (!rootEl) {
            return @{@"ok": @NO, @"error": @"macPlatformElementFromTranslation nil", @"elements": @[]};
        }

        NSInteger budget = 900;
        NSMutableSet *visited = [NSMutableSet set];
        NSMutableDictionary *root = AXSer(rootEl, token, 0, &budget, visited);
        if (!root) return @{@"ok": @NO, @"error": @"serialize failed", @"elements": @[]};

        CGFloat scale = XCDeviceScreenScale(dev);
        CGSize ms = XCDeviceMainScreenSize(dev);
        double defLW = ms.width >= 700 ? ms.width / scale : ms.width;
        double defLH = ms.height >= 700 ? ms.height / scale : ms.height;
        if (defLW < 100) defLW = 402.0;
        if (defLH < 100) defLH = 874.0;

        BOOL hf = NO;
        NSRect sf = AXGetFrame(rootEl, &hf);
        if (!hf || sf.size.width < 50 || sf.size.height < 50) {
            sf = NSMakeRect(0, 0, defLW, defLH);
        }
        NSArray *gridKids = AXGridDiscover(pt, token, sf, initPid, root, visited, &budget);

        int32_t endPid = 0;
        id trAfter = AXFrontmost(pt, token);
        NSNumber *endPidNum = trAfter ? AXKVC(trAfter, @"pid") : nil;
        if ([endPidNum isKindOfClass:[NSNumber class]]) endPid = [endPidNum intValue];

        if (initPid > 0 && endPid > 0 && initPid != endPid && attempt < 1) {
            return [self _treeInner:udid attempt:attempt + 1];
        }
        if (!(initPid > 0 && endPid > 0 && initPid != endPid)) {
            NSMutableArray *merged = [NSMutableArray arrayWithArray:root[@"children"] ?: @[]];
            [merged addObjectsFromArray:gridKids];
            root[@"children"] = merged;
        }

        NSDictionary *rf = root[@"frame"];
        double rw = [rf[@"width"] doubleValue];
        double rh = [rf[@"height"] doubleValue];
        double div = 1.0;
        double defMax = MAX(defLW, defLH);
        if (MAX(rw, rh) > defMax * 1.35) {
            div = scale;
            if (div > 1.1) AXDivideFrames(root, div);
        }
        double lw = (rw > 50 ? rw : defLW) / div;
        double lh = (rh > 50 ? rh : defLH) / div;
        if (lw < 100) lw = defLW;
        if (lh < 100) lh = defLH;

        NSString *appBid = nil;
        for (NSString *k in @[@"bundleIdentifier", @"processBundleIdentifier", @"applicationIdentifier"]) {
            id v = AXKVC(translation, k);
            if ([v isKindOfClass:[NSString class]] && [(NSString *)v length]) { appBid = v; break; }
        }
        if (!appBid.length) appBid = AXBundleIdForPid(initPid);

        return @{
            @"ok": @YES,
            @"logicalWidth": @(lw),
            @"logicalHeight": @(lh),
            @"scale": @(scale),
            @"width": @(lw),
            @"height": @(lh),
            @"bundleId": appBid ?: @"",
            @"pid": @(initPid),
            @"orientation": (lw > lh ? @"landscape" : @"portrait"),
            @"deviceOrientation": XCDeviceOrientationNameString(udid),
            @"screen": @{@"width": @(lw), @"height": @(lh)},
            @"elements": @[root],
            @"root": root,
            @"tree": root
        };
    } @finally {
        [gTokenLock lock];
        [gTokenDevs removeObjectForKey:token];
        [gTokenLock unlock];
    }
}

+ (NSDictionary *)axTreeForUDID:(NSString *)udid {
    AXInitOnce();
    if (!gAXLoaded || !gAXDelegate) {
        return @{@"ok": @NO, @"error": @"AX bridge not initialized", @"elements": @[]};
    }
    __block NSDictionary *res = nil;
    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        [gFetchLock lock];
        @try {
            res = [self _treeInner:udid attempt:0];
        } @catch (NSException *e) {
            res = @{@"ok": @NO, @"error": e.reason ?: @"ax exception", @"elements": @[]};
        }
        [gFetchLock unlock];
        dispatch_semaphore_signal(sem);
    });
    long w = dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(20.0 * NSEC_PER_SEC)));
    if (w != 0 || !res) return @{@"ok": @NO, @"error": @"ax fetch timeout", @"elements": @[]};
    return res;
}

+ (void)_findLabel:(NSString *)target inNode:(NSDictionary *)node exact:(BOOL)exact best:(NSDictionary *__strong *)best area:(CGFloat *)bestArea {
    NSString *l = node[@"label"];
    if (![l isKindOfClass:[NSString class]]) l = @"";
    NSString *l2 = node[@"AXLabel"];
    if (![l2 isKindOfClass:[NSString class]]) l2 = @"";
    NSString *idf = node[@"identifier"];
    if (![idf isKindOfClass:[NSString class]]) idf = @"";
    NSString *vl = node[@"value"];
    if (![vl isKindOfClass:[NSString class]]) vl = @"";
    BOOL m = NO;
    if (exact) {
        m = (l.length && [l caseInsensitiveCompare:target] == NSOrderedSame) ||
            (l2.length && [l2 caseInsensitiveCompare:target] == NSOrderedSame) ||
            (idf.length && [idf caseInsensitiveCompare:target] == NSOrderedSame) ||
            (vl.length && [vl caseInsensitiveCompare:target] == NSOrderedSame);
    } else {
        m = (l.length && [l rangeOfString:target options:NSCaseInsensitiveSearch].location != NSNotFound) ||
            (l2.length && [l2 rangeOfString:target options:NSCaseInsensitiveSearch].location != NSNotFound) ||
            (idf.length && [idf rangeOfString:target options:NSCaseInsensitiveSearch].location != NSNotFound);
    }
    NSDictionary *f = node[@"frame"];
    CGFloat w = [f[@"width"] doubleValue], h = [f[@"height"] doubleValue];
    if (m && w > 2 && h > 2) {
        CGFloat area = w * h;
        if (!*best || area < *bestArea) { *best = node; *bestArea = area; }
    }
    NSArray *ch = node[@"children"];
    if ([ch isKindOfClass:[NSArray class]]) {
        for (id c in ch) {
            if ([c isKindOfClass:[NSDictionary class]]) [self _findLabel:target inNode:c exact:exact best:best area:bestArea];
        }
    }
}

+ (NSDictionary *)tapLabel:(NSString *)label onUDID:(NSString *)udid {
    if (![label isKindOfClass:[NSString class]] || !label.length) {
        return @{@"ok": @NO, @"error": @"label_required"};
    }
    NSDictionary *d = [self axTreeForUDID:udid];
    if (![d[@"ok"] boolValue]) return d;
    double lw = [d[@"logicalWidth"] doubleValue], lh = [d[@"logicalHeight"] doubleValue];
    NSDictionary *found = nil;
    CGFloat bestArea = CGFLOAT_MAX;
    for (id r in d[@"elements"]) {
        [self _findLabel:label inNode:r exact:YES best:&found area:&bestArea];
    }
    if (!found) {
        for (id r in d[@"elements"]) {
            [self _findLabel:label inNode:r exact:NO best:&found area:&bestArea];
        }
    }
    if (!found) return @{@"ok": @NO, @"error": @"label_not_found", @"query": label};
    NSDictionary *f = found[@"frame"];
    double cx = [f[@"x"] doubleValue] + [f[@"width"] doubleValue] * 0.5;
    double cy = [f[@"y"] doubleValue] + [f[@"height"] doubleValue] * 0.5;
    double nx = cx / lw, ny = cy / lh;
    if (nx < -0.05 || nx > 1.05 || ny < -0.05 || ny > 1.05) {
        return @{@"ok": @NO, @"error": @"matched_node_outside_screen", @"nx": @(nx), @"ny": @(ny), @"frame": f};
    }
    XCInputEngine *ie = [XCInputEngine sharedForUDID:udid];
    if (!ie) return @{@"ok": @NO, @"error": @"input_engine_unavailable"};
    NSDictionary *tapRes = [ie tapAtX:(CGFloat)nx y:(CGFloat)ny];
    return @{
        @"ok": @([tapRes[@"ok"] boolValue]),
        @"label": found[@"label"] ?: label,
        @"nx": @(nx),
        @"ny": @(ny),
        @"matchedFrame": f,
        @"tap": tapRes ?: @{}
    };
}

+ (id)_prepareTranslatorForUDID:(NSString *)udid tokenOut:(NSString **)tokenOut devOut:(NSObject **)devOut {
    AXInitOnce();
    if (!gAXLoaded) return nil;
    NSObject *dev = XCDeviceForUDID(udid);
    if (!dev) return nil;
    Class ptCls = NSClassFromString(@"AXPTranslator");
    if (!ptCls) return nil;
    SEL ss = NSSelectorFromString(@"sharedInstance");
    id pt = [ptCls respondsToSelector:ss] ? ((id (*)(id, SEL))[ptCls methodForSelector:ss])(ptCls, ss) : nil;
    if (!pt) return nil;
    NSString *token = [NSUUID UUID].UUIDString;
    [gTokenLock lock];
    gTokenDevs[token] = dev;
    [gTokenLock unlock];
    if (tokenOut) *tokenOut = token;
    if (devOut) *devOut = dev;
    return pt;
}

+ (void)_releaseToken:(NSString *)token {
    if (!token) return;
    [gTokenLock lock];
    [gTokenDevs removeObjectForKey:token];
    [gTokenLock unlock];
}

+ (NSDictionary *)hitTestAtX:(double)nx y:(double)ny onUDID:(NSString *)udid {
    __block NSDictionary *res = nil;
    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        [gFetchLock lock];
        NSString *token = nil;
        NSObject *dev = nil;
        id pt = [self _prepareTranslatorForUDID:udid tokenOut:&token devOut:&dev];
        @try {
            if (!pt) { res = @{@"ok": @NO, @"error": @"ax translator unavailable"}; }
            else {
                CGFloat scale = XCDeviceScreenScale(dev);
                CGSize ms = XCDeviceMainScreenSize(dev);
                double lw = ms.width >= 700 ? ms.width / scale : ms.width;
                double lh = ms.height >= 700 ? ms.height / scale : ms.height;
                id tr = AXFrontmost(pt, token);
                id rootEl = tr ? AXMacElement(pt, tr, token) : nil;
                BOOL hf = NO;
                NSRect rf = rootEl ? AXGetFrame(rootEl, &hf) : NSZeroRect;
                if (hf && rf.size.width > 50) { lw = rf.size.width; lh = rf.size.height; }
                CGPoint ptPos = CGPointMake((CGFloat)(nx * lw), (CGFloat)(ny * lh));
                id trHit = AXObjectAtPoint(pt, ptPos, token);
                if (!trHit) {
                    res = @{@"ok": @NO, @"error": @"no element at point"};
                } else {
                    AXStampToken(trHit, token);
                    id el = AXMacElement(pt, trHit, token);
                    NSInteger b = 120;
                    NSMutableSet *vis = [NSMutableSet set];
                    NSMutableDictionary *node = el ? AXSer(el, token, 0, &b, vis) : nil;
                    NSNumber *pnum = AXKVC(trHit, @"pid");
                    int32_t pid = [pnum isKindOfClass:[NSNumber class]] ? [pnum intValue] : 0;
                    res = @{
                        @"ok": @(node != nil),
                        @"element": node ?: @{},
                        @"pid": @(pid),
                        @"bundleId": AXBundleIdForPid(pid) ?: @"",
                        @"nx": @(nx), @"ny": @(ny)
                    };
                }
            }
        } @catch (NSException *e) {
            res = @{@"ok": @NO, @"error": e.reason ?: @"hitTest exception"};
        } @finally {
            [self _releaseToken:token];
        }
        [gFetchLock unlock];
        dispatch_semaphore_signal(sem);
    });
    long w = dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(10.0 * NSEC_PER_SEC)));
    if (w != 0 || !res) return @{@"ok": @NO, @"error": @"hitTest timeout"};
    return res;
}

+ (NSDictionary *)tapAlertButtonMatching:(NSArray<NSString *> *)labels onUDID:(NSString *)udid {
    if (![labels isKindOfClass:[NSArray class]] || !labels.count) return @{@"ok": @NO, @"error": @"labels required"};
    __block NSDictionary *res = nil;
    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        [gFetchLock lock];
        NSString *token = nil;
        NSObject *dev = nil;
        id pt = [self _prepareTranslatorForUDID:udid tokenOut:&token devOut:&dev];
        @try {
            if (!pt) { res = @{@"ok": @NO, @"error": @"ax translator unavailable"}; }
            else {
                CGFloat scale = XCDeviceScreenScale(dev);
                CGSize ms = XCDeviceMainScreenSize(dev);
                double lw = ms.width >= 700 ? ms.width / scale : ms.width;
                double lh = ms.height >= 700 ? ms.height / scale : ms.height;
                id tr = AXFrontmost(pt, token);
                id rootEl = tr ? AXMacElement(pt, tr, token) : nil;
                BOOL hf = NO;
                NSRect rf = rootEl ? AXGetFrame(rootEl, &hf) : NSZeroRect;
                if (hf && rf.size.width > 50) { lw = rf.size.width; lh = rf.size.height; }
                BOOL foundTap = NO;
                for (CGFloat ny = 0.30; ny <= 0.78 && !foundTap; ny += 0.018) {
                    for (CGFloat nx = 0.32; nx <= 0.70 && !foundTap; nx += 0.06) {
                        CGPoint p = CGPointMake((CGFloat)(nx * lw), (CGFloat)(ny * lh));
                        id trHit = AXObjectAtPoint(pt, p, token);
                        if (!trHit) continue;
                        AXStampToken(trHit, token);
                        id el = AXMacElement(pt, trHit, token);
                        if (!el) continue;
                        NSString *lb = AXStr(el, @[@"accessibilityLabel"]);
                        NSString *role = AXStr(el, @[@"accessibilityRole"]);
                        if (!lb.length) continue;
                        BOOL labelMatch = NO;
                        for (NSString *want in labels) {
                            if ([lb caseInsensitiveCompare:want] == NSOrderedSame) { labelMatch = YES; break; }
                        }
                        if (!labelMatch) continue;
                        if (role.length && ![role containsString:@"Button"] && lb.length > 12) continue;
                        BOOL okF = NO;
                        NSRect fr = AXGetFrame(el, &okF);
                        if (!okF || fr.size.width <= 2 || fr.size.height <= 2) continue;
                        double cx = NSMidX(fr) / lw, cy = NSMidY(fr) / lh;
                        if (cx < 0.02 || cx > 0.98 || cy < 0.02 || cy > 0.98) continue;
                        XCInputEngine *ie = [XCInputEngine sharedForUDID:udid];
                        NSDictionary *tr2 = [ie tapAtX:(CGFloat)cx y:(CGFloat)cy];
                        foundTap = [tr2[@"ok"] boolValue];
                        res = @{@"ok": @(foundTap), @"label": lb, @"nx": @(cx), @"ny": @(cy),
                                @"matchedFrame": @{@"x": @(fr.origin.x), @"y": @(fr.origin.y), @"width": @(fr.size.width), @"height": @(fr.size.height)}};
                    }
                }
                if (!res) res = @{@"ok": @NO, @"error": @"alert_button_not_found"};
            }
        } @catch (NSException *e) {
            res = @{@"ok": @NO, @"error": e.reason ?: @"alert tap exception"};
        } @finally {
            [self _releaseToken:token];
        }
        [gFetchLock unlock];
        dispatch_semaphore_signal(sem);
    });
    long w = dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(15.0 * NSEC_PER_SEC)));
    if (w != 0 || !res) return @{@"ok": @NO, @"error": @"alert tap timeout"};
    return res;
}

@end
