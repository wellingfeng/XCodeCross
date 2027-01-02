#import "HIDInputEngine.h"
#import "ObjCGuard.h"
#import "SimCommon.h"

#import <CoreGraphics/CoreGraphics.h>
#import <mach/mach.h>
#include <mach/mach_time.h>
#import <mach/mach_error.h>
#import <objc/runtime.h>
#import <dlfcn.h>
#import <malloc/malloc.h>
#import <string.h>
#import <math.h>
#include <sched.h>

typedef void *(*XCMouseFn)(CGPoint *, CGPoint *, uint32_t, int32_t, CGFloat, CGFloat, uint32_t);
typedef void *(*XCButtonFn)(int32_t, int32_t, int32_t);
typedef void *(*XCHidArbFn)(uint32_t, uint32_t, uint32_t, uint32_t);
typedef void *(*XCKeyFn)(uint32_t, uint32_t);
typedef id (*XCInitHIDFn)(id, SEL, id, NSError **);
typedef void (*XCSendMsgFn)(id, SEL, void *, BOOL, dispatch_queue_t, id);
typedef BOOL (*XCSendErrFn)(id, SEL, void *, BOOL, NSError **);

static XCMouseFn gMouseFn = NULL;
static XCButtonFn gButtonFn = NULL;
static XCHidArbFn gHidArbFn = NULL;
static XCKeyFn gKeyFn = NULL;
static BOOL gSymsTried = NO;
static NSLock *gSymLock = nil;

static NSMutableDictionary *gInputs = nil;
static NSLock *gInputsLock = nil;
static NSMutableSet *gKeyframeSet = nil;
static NSLock *gKeyframeLock = nil;

static void XCEnsureState(void) {
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        gSymLock = [[NSLock alloc] init];
        gInputs = [NSMutableDictionary dictionary];
        gInputsLock = [[NSLock alloc] init];
        gKeyframeSet = [NSMutableSet set];
        gKeyframeLock = [[NSLock alloc] init];
    });
}




static void XCResolveHIDSymbols(void) {
    XCEnsureState();
    [gSymLock lock];
    if (!gSymsTried) {
        const char *p = "/Applications/Xcode.app/Contents/Developer/Library/PrivateFrameworks/SimulatorKit.framework/SimulatorKit";
        void *h = dlopen(p, RTLD_NOW | RTLD_GLOBAL);
        gMouseFn = (XCMouseFn)dlsym(RTLD_DEFAULT, "IndigoHIDMessageForMouseNSEvent");
        gButtonFn = (XCButtonFn)dlsym(RTLD_DEFAULT, "IndigoHIDMessageForButton");
        gHidArbFn = (XCHidArbFn)dlsym(RTLD_DEFAULT, "IndigoHIDMessageForHIDArbitrary");
        gKeyFn = (XCKeyFn)dlsym(RTLD_DEFAULT, "IndigoHIDMessageForKeyboardArbitrary");
        if (!gMouseFn && h) gMouseFn = (XCMouseFn)dlsym(h, "IndigoHIDMessageForMouseNSEvent");
        if (!gButtonFn && h) gButtonFn = (XCButtonFn)dlsym(h, "IndigoHIDMessageForButton");
        if (!gHidArbFn && h) gHidArbFn = (XCHidArbFn)dlsym(h, "IndigoHIDMessageForHIDArbitrary");
        if (!gKeyFn && h) gKeyFn = (XCKeyFn)dlsym(h, "IndigoHIDMessageForKeyboardArbitrary");
        gSymsTried = YES;
    }
    [gSymLock unlock];
}

static Class XCIndigoClientClass(void) {
    Class c = NSClassFromString(@"_TtC12SimulatorKit24SimDeviceLegacyHIDClient");
    if (!c) c = NSClassFromString(@"SimDeviceLegacyHIDClient");
    if (c) return c;
    int n = objc_getClassList(NULL, 0);
    if (n <= 0) return Nil;
    int cap = n + 256;
    if (cap > 65536) cap = 65536;
    __unsafe_unretained Class *buf = (__unsafe_unretained Class *)malloc(sizeof(Class) * (size_t)cap);
    if (!buf) return Nil;
    int got = objc_getClassList(buf, cap);
    Class found = Nil;
    for (int i = 0; i < got; i++) {
        const char *nm = class_getName(buf[i]);
        if (nm && strstr(nm, "SimDeviceLegacyHIDClient") != NULL) {
            found = buf[i];
            break;
        }
    }
    free(buf);
    return found;
}

static double XCClamp01(double v, double defVal) {
    if (isnan(v)) return defVal;
    if (v < 0.0) return 0.0;
    if (v > 1.0) return 1.0;
    return v;
}

static void XCParseNormPoint(NSDictionary *d, double *xOut, double *yOut, double dx, double dy) {
    double x = dx, y = dy;
    if (d[@"x"]) x = [d[@"x"] doubleValue];
    else if (d[@"nx"]) x = [d[@"nx"] doubleValue];
    if (d[@"y"]) y = [d[@"y"] doubleValue];
    else if (d[@"ny"]) y = [d[@"ny"] doubleValue];
    if (xOut) *xOut = XCClamp01(x, dx);
    if (yOut) *yOut = XCClamp01(y, dy);
}

static uint32_t XCKeyForChar(unichar ch, BOOL *shiftOut) {
    *shiftOut = NO;
    if (ch >= 'a' && ch <= 'z') return 0x04 + (uint32_t)(ch - 'a');
    if (ch >= 'A' && ch <= 'Z') { *shiftOut = YES; return 0x04 + (uint32_t)(ch - 'A'); }
    if (ch >= '1' && ch <= '9') return 0x1E + (uint32_t)(ch - '1');
    switch (ch) {
        case '0': return 0x27;
        case ' ': return 0x2C;
        case '\n': case '\r': return 0x28;
        case '\b': return 0x2A;
        case '\t': return 0x2B;
        case '-': return 0x2D;
        case '=': return 0x2E;
        case '[': return 0x2F;
        case ']': return 0x30;
        case '\\': return 0x31;
        case ';': return 0x33;
        case '\'': return 0x34;
        case '`': return 0x35;
        case ',': return 0x36;
        case '.': return 0x37;
        case '/': return 0x38;
        case '!': *shiftOut = YES; return 0x1E;
        case '@': *shiftOut = YES; return 0x1F;
        case '#': *shiftOut = YES; return 0x20;
        case '$': *shiftOut = YES; return 0x21;
        case '%': *shiftOut = YES; return 0x22;
        case '^': *shiftOut = YES; return 0x23;
        case '&': *shiftOut = YES; return 0x24;
        case '*': *shiftOut = YES; return 0x25;
        case '(': *shiftOut = YES; return 0x26;
        case ')': *shiftOut = YES; return 0x27;
        case '_': *shiftOut = YES; return 0x2D;
        case '+': *shiftOut = YES; return 0x2E;
        case '{': *shiftOut = YES; return 0x2F;
        case '}': *shiftOut = YES; return 0x30;
        case '|': *shiftOut = YES; return 0x31;
        case ':': *shiftOut = YES; return 0x33;
        case '"': *shiftOut = YES; return 0x34;
        case '~': *shiftOut = YES; return 0x35;
        case '<': *shiftOut = YES; return 0x36;
        case '>': *shiftOut = YES; return 0x37;
        case '?': *shiftOut = YES; return 0x38;
        default: return 0;
    }
}

static double XCMachNowMs(void) {
    static double unitMs = 0.0;
    static dispatch_once_t onceT;
    dispatch_once(&onceT, ^{
        mach_timebase_info_data_t tb = {0, 0};
        mach_timebase_info(&tb);
        unitMs = (double)tb.numer / (double)tb.denom / 1000000.0;
    });
    return (double)mach_absolute_time() * unitMs;
}

static BOOL XCTouchRoutedType(NSString *t) {
    NSString *s = [[t description] lowercaseString];
    return [s isEqualToString:@"tap"] || [s isEqualToString:@"touch"] ||
           [s isEqualToString:@"touches"] || [s isEqualToString:@"multitouch"] ||
           [s isEqualToString:@"swipe"] || [s isEqualToString:@"flick"] ||
           [s isEqualToString:@"scroll"] || [s isEqualToString:@"button"];
}

@interface XCInputEngine () {
    dispatch_queue_t _q;
    dispatch_queue_t _hidQ;
    dispatch_queue_t _touchQ;
    dispatch_queue_t _wheelQ;
    double _lastMouseMsgMs;
    double _lastSentRawX;
    double _lastSentRawY;
    BOOL _pendMoveValid;
    double _pendMoveRawX;
    double _pendMoveRawY;
    double _pendMoveRawX2;
    double _pendMoveRawY2;
    BOOL _pendMoveHas2;
    uint32_t _pendMoveEdge;
    BOOL _moveTimerArmed;
    NSObject *_wheelLock;
    BOOL _wheelLoopActive;
    BOOL _wheelCancelFlag;
    double _wheelRemainX;
    double _wheelRemainY;
    double _wheelStartPX;
    double _wheelStartPY;
    double _wheelLastAddMs;
    NSInteger _clientDeviceState;
    double _lastDeviceStateCheck;
    id _client;
    id _completionBlock;
    void *_fingerTemplate;
    BOOL _fingerTemplateBad;
    double _lastHwKbdAt;
    BOOL _touchActive;
    double _lastTouchX;
    double _lastTouchY;
    double _lastTouchX2;
    double _lastTouchY2;
    double _lastNativeScrollAt;
}
@property (nonatomic, strong) NSObject *device;
@property (atomic, copy) NSString *lastHIDError;
@end

@implementation XCInputEngine

+ (instancetype)sharedForUDID:(NSString *)udid {
    if (![udid isKindOfClass:[NSString class]] || udid.length == 0) return nil;
    XCEnsureState();
    [gInputsLock lock];
    XCInputEngine *e = gInputs[udid];
    if (!e) {
        NSObject *dev = XCDeviceForUDID(udid);
        if (dev) {
            e = [[XCInputEngine alloc] initWithUDID:udid device:dev];
            gInputs[udid] = e;
        }
    }
    [gInputsLock unlock];
    return e;
}

+ (void)invalidateForUDID:(NSString *)udid {
    if (!udid) return;
    XCEnsureState();
    [gInputsLock lock];
    XCInputEngine *e = gInputs[udid];
    [gInputs removeObjectForKey:udid];
    [gInputsLock unlock];
    if (e) [e resetClient];
}

+ (void)resetClientForUDID:(NSString *)udid {
    XCInputEngine *e = [self sharedForUDID:udid];
    if (e) [e resetClient];
}

+ (void)requestKeyframe:(NSString *)udid {
    if (!udid) return;
    XCEnsureState();
    [gKeyframeLock lock];
    [gKeyframeSet addObject:udid];
    [gKeyframeLock unlock];
}

+ (BOOL)consumeKeyframeRequest:(NSString *)udid {
    if (!udid) return NO;
    XCEnsureState();
    BOOL yes = NO;
    [gKeyframeLock lock];
    yes = [gKeyframeSet containsObject:udid];
    if (yes) [gKeyframeSet removeObject:udid];
    [gKeyframeLock unlock];
    return yes;
}

- (instancetype)initWithUDID:(NSString *)udid device:(NSObject *)dev {
    self = [super init];
    if (self) {
        _udid = [udid copy];
        _device = dev;
        NSString *tag = udid.length >= 8 ? [udid substringToIndex:8] : udid;
        _q = dispatch_queue_create([[NSString stringWithFormat:@"xc.hid.q.%@", tag] UTF8String], DISPATCH_QUEUE_SERIAL);
        _touchQ = dispatch_queue_create([[NSString stringWithFormat:@"xc.hid.touch.%@", tag] UTF8String], dispatch_queue_attr_make_with_qos_class(DISPATCH_QUEUE_SERIAL, QOS_CLASS_USER_INTERACTIVE, 0));
        _wheelQ = dispatch_queue_create([[NSString stringWithFormat:@"xc.hid.wheel.%@", tag] UTF8String], dispatch_queue_attr_make_with_qos_class(DISPATCH_QUEUE_SERIAL, QOS_CLASS_USER_INTERACTIVE, 0));
        _hidQ = dispatch_queue_create([[NSString stringWithFormat:@"xc.hid.cb.%@", tag] UTF8String], DISPATCH_QUEUE_SERIAL);
        _wheelLock = [[NSObject alloc] init];
        _clientDeviceState = -1;
        __weak XCInputEngine *ws = self;
        _completionBlock = [^(NSError *err) {
            if (err) {
                ws.lastHIDError = err.localizedDescription ?: @"hid error";
                XCInputEngine *ss = ws;
                if (ss) {
                    @synchronized (ss) {
                        ss->_client = nil;
                    }
                }
            }
        } copy];
        _lastHIDError = @"";
    }
    return self;
}

- (void)dealloc {
    if (_fingerTemplate) {
        free(_fingerTemplate);
        _fingerTemplate = NULL;
    }
    _client = nil;
}

- (void)resetClient {
    @synchronized (self) {
        _client = nil;
        _clientDeviceState = -1;
    }
    dispatch_async(_touchQ, ^{
        self->_fingerTemplateBad = NO;
        self->_touchActive = NO;
        self->_pendMoveValid = NO;
    });
}

- (BOOL)sendRaw:(void *)msg {
    @synchronized (self) {
        return [self _sendRawLocked:msg];
    }
}

- (BOOL)_sendRawLocked:(void *)msg {
    if (!msg) return NO;
    XCResolveHIDSymbols();
    @try {
        double nowTs = [[NSDate date] timeIntervalSince1970];
        if (!_client || nowTs - _lastDeviceStateCheck > 2.0) {
            _lastDeviceStateCheck = nowTs;
            NSObject *d0 = self.device ?: XCDeviceForUDID(_udid);
            if (d0) {
                self.device = d0;
                id stObj = [d0 valueForKey:@"state"];
                NSInteger stv = [stObj respondsToSelector:@selector(integerValue)] ? [stObj integerValue] : 3;
                if (_client && _clientDeviceState >= 0 && stv != _clientDeviceState) {
                    _client = nil;
                }
                if (_client && stv != 3) _client = nil;
                _clientDeviceState = stv;
            }
        }
        if (!_client) {
            if (_clientDeviceState >= 0 && _clientDeviceState != 3) { free(msg); return NO; }
            NSObject *dev = self.device ?: XCDeviceForUDID(_udid);
            self.device = dev;
            if (!dev) { free(msg); self.lastHIDError = @"device unavailable"; return NO; }
            Class cls = XCIndigoClientClass();
            if (!cls) { free(msg); self.lastHIDError = @"SimDeviceLegacyHIDClient class not found"; return NO; }
            SEL isel = NSSelectorFromString(@"initWithDevice:error:");
            id obj = [cls alloc];
            if (![obj respondsToSelector:isel]) { free(msg); self.lastHIDError = @"initWithDevice missing"; return NO; }
            NSError *err = nil;
            IMP imp = [obj methodForSelector:isel];
            _client = ((XCInitHIDFn)imp)(obj, isel, dev, &err);
            if (!_client) {
                free(msg);
                self.lastHIDError = err.localizedDescription ?: @"hid client init failed";
                return NO;
            }
        }
        SEL ssel = NSSelectorFromString(@"sendWithMessage:freeWhenDone:completionQueue:completion:");
        if ([_client respondsToSelector:ssel]) {
            IMP imp = [_client methodForSelector:ssel];
            ((XCSendMsgFn)imp)(_client, ssel, msg, YES, _hidQ, _completionBlock);
            return YES;
        }
        SEL fsel = NSSelectorFromString(@"sendWithMessage:freeWhenDone:error:");
        if ([_client respondsToSelector:fsel]) {
            NSError *err = nil;
            BOOL ok = ((XCSendErrFn)[_client methodForSelector:fsel])(_client, fsel, msg, NO, &err);
            if (!ok) {
                free(msg);
                self.lastHIDError = err.localizedDescription ?: @"hid send failed";
            }
            return ok;
        }
        free(msg);
        _client = nil;
        self.lastHIDError = @"no sendWithMessage selector";
        return NO;
    } @catch (NSException *e) {
        free(msg);
        _client = nil;
        self.lastHIDError = e.reason ?: @"hid exception";
        return NO;
    }
}

static void XCMapUprightToRawInput(NSString *udid, double *x, double *y) {
    int rq = XCCurrentRotateCCWQuarters(udid);
    double ux = XCClamp01(*x, 0.5), uy = XCClamp01(*y, 0.5);
    double rx = ux, ry = uy;
    if (rq == 1) { rx = 1.0 - uy; ry = ux; }
    else if (rq == 2) { rx = 1.0 - ux; ry = 1.0 - uy; }
    else if (rq == 3) { rx = uy; ry = 1.0 - ux; }
    *x = XCClamp01(rx, 0.5);
    *y = XCClamp01(ry, 0.5);
}

- (BOOL)_sendMouseRawX1:(double)rx1 y1:(double)ry1 x2:(double)rx2 y2:(double)ry2 has2:(BOOL)has2 type:(int32_t)type edge:(uint32_t)edge {
    XCResolveHIDSymbols();
    if (!gMouseFn) { self.lastHIDError = @"IndigoHIDMessageForMouseNSEvent missing"; return NO; }
    CGPoint p1 = CGPointMake((CGFloat)rx1, (CGFloat)ry1);
    CGPoint p2 = CGPointMake((CGFloat)rx2, (CGFloat)ry2);
    double tCall = XCMachNowMs();
    void *m = gMouseFn(&p1, has2 ? &p2 : NULL, 0x32, type, 1.0, 1.0, edge);
    if (!m) {
        if (type == 6) return YES;
        return NO;
    }
    if (type == 1 || type == 6) {
        _lastMouseMsgMs = tCall;
        _lastSentRawX = rx1;
        _lastSentRawY = ry1;
    } else if (type == 2) {
        _lastMouseMsgMs = tCall;
    }
    return [self sendRaw:m];
}

- (BOOL)mX:(double)x y:(double)y t:(int32_t)type e:(uint32_t)edge {
    XCResolveHIDSymbols();
    if (!gMouseFn) { self.lastHIDError = @"IndigoHIDMessageForMouseNSEvent missing"; return NO; }
    XCMapUprightToRawInput(_udid, &x, &y);
    return [self _sendMouseRawX1:x y1:y x2:x y2:y has2:NO type:type edge:edge];
}

- (void)_sleepUntilMs:(double)targetMs {
    double now = XCMachNowMs();
    while (now < targetMs) {
        sched_yield();
        now = XCMachNowMs();
    }
}

- (void)_waitTouchGapMs:(double)minGapMs {
    if (_lastMouseMsgMs <= 0.0) return;
    [self _sleepUntilMs:(_lastMouseMsgMs + minGapMs)];
}

- (void)_armMoveTimer:(double)delayMs {
    if (_moveTimerArmed) return;
    _moveTimerArmed = YES;
    double d = delayMs > 0.5 ? delayMs : 0.5;
    __weak XCInputEngine *ws = self;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(d * NSEC_PER_MSEC)), _touchQ, ^{
        XCInputEngine *ss = ws;
        if (ss) [ss _flushPendMove];
    });
}

- (void)_flushPendMove {
    _moveTimerArmed = NO;
    if (!_pendMoveValid || !_touchActive) { _pendMoveValid = NO; return; }
    double dt = XCMachNowMs() - _lastMouseMsgMs;
    if (dt < 17.2) {
        [self _armMoveTimer:(17.4 - dt)];
        return;
    }
    _pendMoveValid = NO;
    (void)[self _sendMouseRawX1:_pendMoveRawX y1:_pendMoveRawY x2:_pendMoveRawX2 y2:_pendMoveRawY2 has2:_pendMoveHas2 type:6 edge:_pendMoveEdge];
}

- (BOOL)_emitTouchRawSmartX1:(double)rx1 y1:(double)ry1 x2:(double)rx2 y2:(double)ry2 has2:(BOOL)has2 type:(int32_t)mt edge:(uint32_t)edge {
    if (mt == 6) {
        double dt = _lastMouseMsgMs > 0.0 ? (XCMachNowMs() - _lastMouseMsgMs) : 100.0;
        if (dt < 17.2) {
            _pendMoveValid = YES;
            _pendMoveRawX = rx1; _pendMoveRawY = ry1;
            _pendMoveRawX2 = rx2; _pendMoveRawY2 = ry2;
            _pendMoveHas2 = has2;
            _pendMoveEdge = edge;
            [self _armMoveTimer:(17.4 - dt)];
            return YES;
        }
        _pendMoveValid = NO;
        return [self _sendMouseRawX1:rx1 y1:ry1 x2:rx2 y2:ry2 has2:has2 type:6 edge:edge];
    }
    if (mt == 1) {
        [self _cancelWheelSessionOnTouchQ:YES];
        _pendMoveValid = NO;
        [self _waitTouchGapMs:17.0];
        return [self _sendMouseRawX1:rx1 y1:ry1 x2:rx2 y2:ry2 has2:has2 type:1 edge:edge];
    }
    if (mt == 2) {
        BOOL hadPend = _pendMoveValid;
        _pendMoveValid = NO;
        BOOL movedSinceLast = hadPend || fabs(rx1 - _lastSentRawX) > 0.0004 || fabs(ry1 - _lastSentRawY) > 0.0004;
        if (movedSinceLast) {
            [self _waitTouchGapMs:17.5];
            (void)[self _sendMouseRawX1:rx1 y1:ry1 x2:rx2 y2:ry2 has2:has2 type:6 edge:edge];
        }
        [self _waitTouchGapMs:11.0];
        return [self _sendMouseRawX1:rx1 y1:ry1 x2:rx2 y2:ry2 has2:has2 type:2 edge:edge];
    }
    return [self _sendMouseRawX1:rx1 y1:ry1 x2:rx2 y2:ry2 has2:has2 type:mt edge:edge];
}

- (BOOL)_sendButtonLockedSrc:(int32_t)src target:(int32_t)target holdSec:(double)hold {
    XCResolveHIDSymbols();
    if (!gButtonFn) { self.lastHIDError = @"IndigoHIDMessageForButton missing"; return NO; }
    void *d = gButtonFn(src, 1, target);
    BOOL ok1 = [self sendRaw:d];
    if (!ok1) return NO;
    double hs = hold > 0.01 ? hold : 0.04;
    usleep((useconds_t)(hs * 1000000.0));
    void *u = gButtonFn(src, 2, target);
    return [self sendRaw:u];
}

- (BOOL)keyU:(uint32_t)usage down:(BOOL)down {
    XCResolveHIDSymbols();
    if (!gKeyFn) { self.lastHIDError = @"Indigo key symbol missing"; return NO; }
    return [self sendRaw:gKeyFn(usage, down ? 1 : 2)];
}

- (BOOL)_ensureHwKbdLocked {
    double now = [NSDate date].timeIntervalSince1970;
    if (now - _lastHwKbdAt < 4.0) return YES;
    _lastHwKbdAt = now;
    NSObject *dev = self.device;
    if (!dev) dev = XCDeviceForUDID(_udid);
    if (!dev) return NO;
    @try {
        SEL sel = NSSelectorFromString(@"setHardwareKeyboardEnabled:keyboardType:error:");
        if (![dev respondsToSelector:sel]) return NO;
        typedef BOOL (*Fn)(id, SEL, BOOL, unsigned char, NSError **);
        IMP imp = [dev methodForSelector:sel];
        NSError *err = nil;
        BOOL ok = ((Fn)imp)(dev, sel, YES, (unsigned char)0, &err);
        if (!ok) {
            err = nil;
            ok = ((Fn)imp)(dev, sel, YES, (unsigned char)1, &err);
        }
        if (!ok) self.lastHIDError = err.localizedDescription ?: @"hw keyboard failed";
        return ok;
    } @catch (NSException *e) {
        self.lastHIDError = e.reason ?: @"hw keyboard exception";
        return NO;
    }
}

- (BOOL)_buildFingerTemplateLocked {
    if (_fingerTemplate) return YES;
    if (_fingerTemplateBad) return NO;
    XCResolveHIDSymbols();
    if (!gMouseFn) { _fingerTemplateBad = YES; return NO; }
    CGPoint a = CGPointMake(0, 0);
    CGPoint b = CGPointMake(0, 0);
    void *tpl = gMouseFn(&a, &b, 0x32, 1, 1.0, 1.0, 0);
    if (!tpl) { _fingerTemplateBad = YES; return NO; }
    size_t sz = malloc_size(tpl);
    uint32_t blockSize = 0;
    uint32_t blockCount = 0;
    if (sz >= 0x20) {
        memcpy(&blockSize, (uint8_t *)tpl + 0x18, 4);
        memcpy(&blockCount, (uint8_t *)tpl + 0x1C, 4);
    }
    if (sz < 0x20 + 3 * 0xA0 || blockSize != 0xA0 || blockCount < 3) {
        XCLog(@"finger template mismatch size=%zu bs=0x%x bc=%u", sz, blockSize, blockCount);
        free(tpl);
        _fingerTemplateBad = YES;
        self.lastHIDError = [NSString stringWithFormat:@"template mismatch sz=%zu bs=0x%x bc=%u", sz, blockSize, blockCount];
        return NO;
    }
    _fingerTemplate = tpl;
    return YES;
}

- (BOOL)touchesList:(NSArray *)fingers down:(BOOL)down {
    XCResolveHIDSymbols();
    if (!gMouseFn) { self.lastHIDError = @"IndigoHIDMessageForMouseNSEvent missing"; return NO; }
    if (![fingers isKindOfClass:[NSArray class]]) fingers = @[];
    NSUInteger n = fingers.count;
    if (n == 0 && down) return NO;

    double x1 = _lastTouchX, y1 = _lastTouchY, x2 = _lastTouchX2, y2 = _lastTouchY2;
    BOOL has2 = NO;
    if (n > 0) {
        NSDictionary *f0 = [fingers[0] isKindOfClass:[NSDictionary class]] ? fingers[0] : @{};
        double ux = 0.5, uy = 0.5;
        XCParseNormPoint(f0, &ux, &uy, 0.5, 0.5);
        x1 = ux; y1 = uy;
        XCMapUprightToRawInput(_udid, &x1, &y1);
        if (n >= 2) {
            NSDictionary *f1 = [fingers[1] isKindOfClass:[NSDictionary class]] ? fingers[1] : @{};
            double ux2 = 0.5, uy2 = 0.5;
            XCParseNormPoint(f1, &ux2, &uy2, 0.5, 0.5);
            x2 = ux2; y2 = uy2;
            XCMapUprightToRawInput(_udid, &x2, &y2);
            has2 = YES;
        }
    }

    int32_t mt = 6;
    if (down) {
        if (!_touchActive) {
            mt = 1;
            _touchActive = YES;
        } else {
            mt = 6;
        }
    } else {
        mt = 2;
        _touchActive = NO;
    }

    _lastTouchX = x1; _lastTouchY = y1;
    _lastTouchX2 = x2; _lastTouchY2 = y2;

    return [self _emitTouchRawSmartX1:x1 y1:y1 x2:x2 y2:y2 has2:has2 type:mt edge:0];
}

- (NSDictionary *)tapLockedX:(double)x y:(double)y {
    BOOL ok1 = [self mX:x y:y t:1 e:0];
    if (!ok1) return @{@"ok": @NO, @"error": self.lastHIDError ?: @"tap failed"};
    usleep(45000);
    BOOL ok2 = [self mX:x y:y t:2 e:0];
    return @{@"ok": @(ok2)};
}

- (NSDictionary *)_btnRaw:(NSString *)rawName {
    NSString *name = [rawName lowercaseString];
    if (!name) name = @"";
    NSObject *dev = self.device;
    if (!dev) dev = XCDeviceForUDID(_udid);

    if ([name isEqualToString:@"home"]) {
        if (_touchActive) return @{@"ok": @NO, @"button": @"home", @"error": @"touch active"};
        BOOL ok = [self _btn:0x0 dirTarget:0x33];
        return @{@"ok": @(ok), @"button": @"home"};
    }
    if ([name isEqualToString:@"flick_home"] || [name isEqualToString:@"home_flick"]) {
        return [self _sw:0.5 y1:0.96 x2:0.5 y2:0.70 dur:180 edge:3];
    }
    if ([name isEqualToString:@"swipe_home"] || [name isEqualToString:@"home_gesture"]) {
        return [self _sw:0.5 y1:0.96 x2:0.5 y2:0.32 dur:320 edge:3];
    }
    if ([name isEqualToString:@"app_switcher"] || [name isEqualToString:@"multitask"]) {
        if (_touchActive) return @{@"ok": @NO, @"button": @"app_switcher", @"error": @"touch active"};
        _pendMoveValid = NO;
        [self _waitTouchGapMs:17.5];
        BOOL ok1 = [self _mouse:0.5 y:0.985 type:1 edge:3];
        int steps = 13;
        double stepMs = 250.0 / (double)steps;
        double t0 = XCMachNowMs();
        for (int i = 1; i <= steps; i++) {
            double target = t0 + stepMs * (double)i;
            double d = target - XCMachNowMs();
            if (d > 0) usleep((useconds_t)(d * 1000.0));
            double t = (double)i / (double)steps;
            (void)[self _mouse:0.5 y:0.985 + (0.70 - 0.985) * t type:6 edge:3];
        }
        usleep(400000);
        [self _waitTouchGapMs:12.0];
        BOOL ok2 = [self _mouse:0.5 y:0.70 type:2 edge:3];
        return @{@"ok": @(ok1 && ok2), @"button": @"app_switcher"};
    }
    if ([name isEqualToString:@"lock"] || [name isEqualToString:@"power"] || [name isEqualToString:@"sleep"]) {
        return @{@"ok": @([self _btn:0x1 dirTarget:0x33]), @"button": name};
    }
    if ([name isEqualToString:@"side_button"] || [name isEqualToString:@"side"] || [name isEqualToString:@"power_button"]) {
        return @{@"ok": @([self _btn:0xbb8 dirTarget:0x33]), @"button": name};
    }
    if ([name isEqualToString:@"siri"]) {
        return @{@"ok": @([self _btn:0x400002 dirTarget:0x33]), @"button": name};
    }
    if ([name isEqualToString:@"software_keyboard"] || [name isEqualToString:@"keyboard"] || [name isEqualToString:@"toggle_keyboard"]) {
        return @{@"ok": @([self _btn:0x3f0 dirTarget:0x33]), @"button": name};
    }
    if ([name isEqualToString:@"volume_up"] || [name isEqualToString:@"volumeup"]) {
        XCResolveHIDSymbols();
        BOOL okv = gHidArbFn ? [self sendRaw:gHidArbFn(0x32, 0x0c, 0xe9, 1)] : NO;
        usleep(35000);
        if (gHidArbFn) [self sendRaw:gHidArbFn(0x32, 0x0c, 0xe9, 2)];
        return @{@"ok": @(okv), @"button": name};
    }
    if ([name isEqualToString:@"volume_down"] || [name isEqualToString:@"volumedown"]) {
        XCResolveHIDSymbols();
        BOOL okv = gHidArbFn ? [self sendRaw:gHidArbFn(0x32, 0x0c, 0xea, 1)] : NO;
        usleep(35000);
        if (gHidArbFn) [self sendRaw:gHidArbFn(0x32, 0x0c, 0xea, 2)];
        return @{@"ok": @(okv), @"button": name};
    }
    return @{@"ok": @NO, @"missing": @YES, @"error": [NSString stringWithFormat:@"unknown button: %@", name]};
}
- (BOOL)_btn:(int32_t)src dirTarget:(int32_t)target {
    XCResolveHIDSymbols();
    if (!gButtonFn) { self.lastHIDError = @"IndigoHIDMessageForButton missing"; return NO; }
    double hs = (src == 0x400002) ? 0.3 : 0.05;
    void *d = gButtonFn(src, 1, target);
    BOOL ok1 = [self sendRaw:d];
    if (!ok1) return NO;
    usleep((useconds_t)(hs * 1000000.0));
    void *u = gButtonFn(src, 2, target);
    return [self sendRaw:u];
}

- (NSDictionary *)_queueNativeScrollDX:(double)dx dy:(double)dy px:(double)sx py:(double)sy {
    if (!isfinite(sx) || sx < 0.0 || sx > 1.0) sx = 0.5;
    if (!isfinite(sy) || sy < 0.0 || sy > 1.0) sy = 0.5;
    if (!isfinite(dx)) dx = 0.0;
    if (!isfinite(dy)) dy = 0.0;
    double tx = [self _wheelUnitTravel:dx];
    double ty = [self _wheelUnitTravel:dy];
    if (tx == 0.0 && ty == 0.0) return @{@"ok": @YES, @"ignored": @YES};
    BOOL startLoop = NO;
    @synchronized (_wheelLock) {
        if (_touchActive) return @{@"ok": @YES, @"ignored": @YES};
        if (_wheelLoopActive) {
            _wheelRemainX += tx;
            _wheelRemainY += ty;
            if (_wheelRemainX > 0.5) _wheelRemainX = 0.5;
            if (_wheelRemainX < -0.5) _wheelRemainX = -0.5;
            if (_wheelRemainY > 0.5) _wheelRemainY = 0.5;
            if (_wheelRemainY < -0.5) _wheelRemainY = -0.5;
            _wheelLastAddMs = XCMachNowMs();
            return @{@"ok": @YES, @"merged": @YES};
        }
        _wheelLoopActive = YES;
        _wheelCancelFlag = NO;
        _wheelRemainX = tx;
        _wheelRemainY = ty;
        _wheelStartPX = sx;
        _wheelStartPY = sy;
        _wheelLastAddMs = XCMachNowMs();
        startLoop = YES;
    }
    if (startLoop) {
        __weak XCInputEngine *wself = self;
        dispatch_async(_wheelQ, ^{
            XCInputEngine *sself = wself;
            if (sself) [sself _wheelRunLoop];
        });
    }
    return @{@"ok": @YES, @"queued": @YES};
}

- (double)_wheelUnitTravel:(double)v {
    double av = fabs(v);
    if (av < 1e-6) return 0.0;
    double travel = (av <= 3.0) ? (v * 0.16) : (v * (0.16 / 120.0));
    if (travel > 0.45) travel = 0.45;
    if (travel < -0.45) travel = -0.45;
    return travel;
}

- (void)_cancelWheelSessionOnTouchQ:(BOOL)sendUp {
    (void)sendUp;
    double deadline = XCMachNowMs() + 180.0;
    @synchronized (_wheelLock) {
        if (_wheelLoopActive) _wheelCancelFlag = YES;
    }
    while (XCMachNowMs() < deadline) {
        BOOL active = NO;
        @synchronized (_wheelLock) { active = _wheelLoopActive; }
        if (!active) break;
        sched_yield();
    }
}

- (void)_wheelRunLoop {
    double rx0, ry0, sx0, sy0;
    @synchronized (_wheelLock) {
        if (_wheelCancelFlag) {
            _wheelLoopActive = NO;
            _wheelCancelFlag = NO;
            return;
        }
        rx0 = _wheelRemainX;
        ry0 = _wheelRemainY;
        sx0 = _wheelStartPX;
        sy0 = _wheelStartPY;
    }
    double wantY = sy0 + ry0 * 0.5;
    if (wantY < 0.20) wantY = 0.20;
    if (wantY > 0.82) wantY = 0.82;
    double wantX = sx0 + rx0 * 0.5;
    if (wantX < 0.20) wantX = 0.20;
    if (wantX > 0.80) wantX = 0.80;
    _pendMoveValid = NO;
    [self _waitTouchGapMs:17.5];
    if (![self mX:wantX y:wantY t:1 e:0]) {
        @synchronized (_wheelLock) { _wheelLoopActive = NO; _wheelCancelFlag = NO; }
        return;
    }
    double curX = wantX, curY = wantY;
    double t0 = XCMachNowMs();
    int stepIdx = 1;
    const double stepCap = 0.022;
    while (stepIdx < 800) {
        double targetT = t0 + 20.0 * (double)stepIdx;
        double nowT = XCMachNowMs();
        if (nowT > targetT + 45.0) {
            t0 = nowT - 20.0 * (double)stepIdx;
            targetT = nowT;
        }
        [self _sleepUntilMs:targetT];

        double rx, ry, lastAdd;
        BOOL cancelled = NO;
        @synchronized (_wheelLock) {
            cancelled = _wheelCancelFlag;
            rx = _wheelRemainX;
            ry = _wheelRemainY;
            lastAdd = _wheelLastAddMs;
        }
        if (cancelled) break;

        double sxStep = rx * 0.42, syStep = ry * 0.42;
        if (sxStep > stepCap) sxStep = stepCap;
        if (sxStep < -stepCap) sxStep = -stepCap;
        if (syStep > stepCap) syStep = stepCap;
        if (syStep < -stepCap) syStep = -stepCap;
        if (fabs(rx) < 0.0012) sxStep = rx;
        if (fabs(ry) < 0.0012) syStep = ry;

        double nx = curX - sxStep, ny = curY - syStep;
        double tx = nx, ty = ny;
        if (tx < 0.14) tx = 0.14;
        if (tx > 0.86) tx = 0.86;
        if (ty < 0.16) ty = 0.16;
        if (ty > 0.86) ty = 0.86;
        double usedX = curX - tx, usedY = curY - ty;

        @synchronized (_wheelLock) {
            _wheelRemainX = rx - usedX;
            _wheelRemainY = ry - usedY;
            if (nx < 0.14 || nx > 0.86) _wheelRemainX = 0.0;
            if (ny < 0.16 || ny > 0.86) _wheelRemainY = 0.0;
        }

        if (fabs(usedX) > 0.0003 || fabs(usedY) > 0.0003) {
            [self _waitTouchGapMs:18.5];
            (void)[self mX:tx y:ty t:6 e:0];
            curX = tx;
            curY = ty;
        }

        double quietMs = XCMachNowMs() - lastAdd;
        BOOL remDone = fabs(_wheelRemainX) < 0.0012 && fabs(_wheelRemainY) < 0.0012;
        BOOL finish = NO;
        @synchronized (_wheelLock) {
            quietMs = XCMachNowMs() - _wheelLastAddMs;
            remDone = fabs(_wheelRemainX) < 0.0012 && fabs(_wheelRemainY) < 0.0012;
            if (_wheelCancelFlag || (remDone && quietMs >= 115.0)) {
                _wheelLoopActive = NO;
                _wheelCancelFlag = NO;
                _wheelRemainX = 0.0;
                _wheelRemainY = 0.0;
                finish = YES;
            }
        }
        if (finish) break;
        stepIdx++;
    }
    _pendMoveValid = NO;
    [self _waitTouchGapMs:12.0];
    (void)[self mX:curX y:curY t:2 e:0];
    @synchronized (_wheelLock) {
        _wheelLoopActive = NO;
        _wheelCancelFlag = NO;
        _wheelRemainX = 0.0;
        _wheelRemainY = 0.0;
    }
}



- (NSDictionary *)_sw:(double)x1 y1:(double)y1 x2:(double)x2 y2:(double)y2 dur:(double)dur edge:(uint32_t)edge {
    if (dur < 38.0) dur = 38.0;
    int steps = (int)floor(dur / 19.0);
    if (steps < 2) steps = 2;
    if (steps > 80) steps = 80;
    double stepMs = dur / (double)steps;
    [self _cancelWheelSessionOnTouchQ:YES];
    _pendMoveValid = NO;
    [self _waitTouchGapMs:17.5];
    BOOL okAll = [self _mouse:x1 y:y1 type:1 edge:edge];
    double t0 = XCMachNowMs();
    for (int i = 1; i <= steps; i++) {
        double target = t0 + stepMs * (double)i;
        [self _sleepUntilMs:target];
        double t = (double)i / (double)steps;
        double cx = x1 + (x2 - x1) * t;
        double cy = y1 + (y2 - y1) * t;
        if (![self _mouse:cx y:cy type:6 edge:edge]) okAll = NO;
    }
    [self _waitTouchGapMs:12.0];
    BOOL okEnd = [self _mouse:x2 y:y2 type:2 edge:edge];
    return @{@"ok": @(okAll && okEnd), @"steps": @(steps)};
}

- (BOOL)_mouse:(double)x y:(double)y type:(int32_t)type edge:(uint32_t)edge {
    return [self mX:x y:y t:type e:edge];
}

- (NSDictionary *)_tapAt:(double)x y:(double)y {
    return [self tapAtXY:x y:y];
}

- (BOOL)_sendKeyOnce:(uint32_t)usage down:(BOOL)down {
    return [self keyU:usage down:down];
}

- (BOOL)_hwKbd {
    return [self _ensureHwKbdLocked];
}

- (NSDictionary *)_rot:(id)orientation {
    int orient = 0;
    if ([orientation isKindOfClass:[NSNumber class]]) {
        orient = [orientation intValue];
    } else if ([orientation isKindOfClass:[NSString class]]) {
        NSString *s = [(NSString *)orientation lowercaseString];
        s = [s stringByReplacingOccurrencesOfString:@"_" withString:@""];
        s = [s stringByReplacingOccurrencesOfString:@"-" withString:@""];
        if ([s isEqualToString:@"portrait"]) orient = 1;
        else if ([s isEqualToString:@"upsidedown"]) orient = 2;
        else if ([s isEqualToString:@"portraitupsidedown"]) orient = 2;
        else if ([s isEqualToString:@"landscaperight"]) orient = 4;
        else if ([s isEqualToString:@"right"]) orient = 4;
        else if ([s isEqualToString:@"landscapeleft"]) orient = 3;
        else if ([s isEqualToString:@"left"]) orient = 3;
        else orient = [orientation intValue];
    }
    if (orient < 1 || orient > 4) {
        return @{@"ok": @NO, @"error": @"invalid orientation"};
    }
    NSObject *dev = XCDeviceForUDID(_udid) ?: self.device;
    if (dev) self.device = dev;
    @try {
        SEL ls = NSSelectorFromString(@"lookup:error:");
        if (!dev || ![dev respondsToSelector:ls]) {
            return @{@"ok": @NO, @"error": @"lookup:error: unsupported"};
        }
        typedef mach_port_t (*LookupFn)(id, SEL, id, NSError **);
        IMP imp = [dev methodForSelector:ls];
        NSError *err = nil;
        mach_port_t port = ((LookupFn)imp)(dev, ls, @"PurpleWorkspacePort", &err);
        if (!MACH_PORT_VALID(port)) {
            NSString *m = err.localizedDescription ?: @"invalid port";
            return @{@"ok": @NO, @"error": m};
        }
        uint8_t buf[112];
        memset(buf, 0, sizeof(buf));
        uint32_t bits = 0x13;
        uint32_t sz = 108;
        uint32_t rp = (uint32_t)port;
        uint32_t lp = 0;
        int32_t mid = 0x7B;
        memcpy(buf + 0, &bits, 4);
        memcpy(buf + 4, &sz, 4);
        memcpy(buf + 8, &rp, 4);
        memcpy(buf + 12, &lp, 4);
        memcpy(buf + 16, &lp, 4);
        memcpy(buf + 20, &mid, 4);
        uint32_t f1 = 50 | 0x20000;
        uint32_t f2 = 4;
        uint32_t f3 = (uint32_t)orient;
        memcpy(buf + 0x18, &f1, 4);
        memcpy(buf + 0x48, &f2, 4);
        memcpy(buf + 0x4C, &f3, 4);
        kern_return_t kr = mach_msg((mach_msg_header_t *)buf, MACH_SEND_MSG | MACH_SEND_TIMEOUT, 108, 0, MACH_PORT_NULL, 1500, MACH_PORT_NULL);
        if (kr != KERN_SUCCESS) {
            NSError *err2 = nil;
            mach_port_t port2 = ((LookupFn)imp)(dev, ls, @"PurpleWorkspacePort", &err2);
            if (MACH_PORT_VALID(port2)) {
                rp = (uint32_t)port2;
                memcpy(buf + 8, &rp, 4);
                kr = mach_msg((mach_msg_header_t *)buf, MACH_SEND_MSG | MACH_SEND_TIMEOUT, 108, 0, MACH_PORT_NULL, 1500, MACH_PORT_NULL);
            }
        }
        usleep(350000);
        if (kr != KERN_SUCCESS) {
            return @{@"ok": @NO, @"kr": @(kr), @"orientation": @(orient), @"error": [NSString stringWithFormat:@"%s", mach_error_string(kr)]};
        }
        XCNoteRotationRequest(_udid, orient);
        return @{@"ok": @YES, @"orientation": @(orient), @"kr": @0, @"effectiveOrientation": XCDeviceOrientationNameString(_udid)};
    } @catch (NSException *e) {
        return @{@"ok": @NO, @"error": e.reason ?: @"rotate exc"};
    }
}

- (NSDictionary *)_swipeParams:(NSDictionary *)body {
    double x1 = 0.5, y1 = 0.7, x2 = 0.5, y2 = 0.3;
    NSDictionary *from = [body[@"from"] isKindOfClass:[NSDictionary class]] ? body[@"from"] : nil;
    NSDictionary *to = [body[@"to"] isKindOfClass:[NSDictionary class]] ? body[@"to"] : nil;
    if (body[@"x1"]) x1 = [body[@"x1"] doubleValue];
    else if (body[@"nx1"]) x1 = [body[@"nx1"] doubleValue];
    else if (from) x1 = [from[@"x"] doubleValue];
    if (body[@"y1"]) y1 = [body[@"y1"] doubleValue];
    else if (body[@"ny1"]) y1 = [body[@"ny1"] doubleValue];
    else if (from) y1 = [from[@"y"] doubleValue];
    if (body[@"x2"]) x2 = [body[@"x2"] doubleValue];
    else if (body[@"nx2"]) x2 = [body[@"nx2"] doubleValue];
    else if (to) x2 = [to[@"x"] doubleValue];
    if (body[@"y2"]) y2 = [body[@"y2"] doubleValue];
    else if (body[@"ny2"]) y2 = [body[@"ny2"] doubleValue];
    else if (to) y2 = [to[@"y"] doubleValue];
    x1 = XCClamp01(x1, 0.5); x2 = XCClamp01(x2, 0.5);
    y1 = XCClamp01(y1, 0.7); y2 = XCClamp01(y2, 0.3);
    double dur = 300.0;
    if (body[@"duration_ms"]) dur = [body[@"duration_ms"] doubleValue];
    else if (body[@"duration"]) {
        double d = [body[@"duration"] doubleValue];
        dur = d < 20.0 ? d * 1000.0 : d;
    }
    uint32_t edge = body[@"edge"] ? [body[@"edge"] unsignedIntValue] : 0;
    return [self _sw:x1 y1:y1 x2:x2 y2:y2 dur:dur edge:edge];
}
- (void)_sendAsciiRun:(NSString *)run typed:(NSUInteger *)typedOk {
    [self _hwKbd];
    NSUInteger n = 0;
    for (NSUInteger i = 0; i < run.length; i++) {
        unichar ch = [run characterAtIndex:i];
        BOOL sh = NO;
        uint32_t u = XCKeyForChar(ch, &sh);
        if (u == 0) continue;
        if (sh) [self _sendKeyOnce:0xE1 down:YES];
        BOOL kd = [self _sendKeyOnce:u down:YES];
        usleep(16000);
        BOOL ku = [self _sendKeyOnce:u down:NO];
        if (sh) [self _sendKeyOnce:0xE1 down:NO];
        usleep(16000);
        if (kd && ku) n++;
    }
    if (typedOk) *typedOk += n;
}

- (NSDictionary *)_textBody:(NSDictionary *)body {
    NSString *txt = [body[@"text"] isKindOfClass:[NSString class]] ? body[@"text"] : @"";
    [self _hwKbd];
    NSString *method = [[body[@"method"] description] lowercaseString];
    if (![method isEqualToString:@"keys"] && txt.length > 0) {
        NSString *saved = nil;
        XCProcResult *pr0 = XCSimctl(@[@"pbpaste", _udid], nil, 10);
        if (pr0.rc == 0) saved = [pr0.outString copy];
        XCProcResult *pc = XCSimctl(@[@"pbcopy", _udid], txt, 10);
        if (pc.rc != 0) {
            return @{@"ok": @NO, @"error": pc.errString ?: @"pbcopy failed", @"usedPaste": @NO};
        }
        usleep(120000);
        [self _sendKeyOnce:0xE3 down:YES];
        usleep(25000);
        [self _sendKeyOnce:0x19 down:YES];
        usleep(35000);
        [self _sendKeyOnce:0x19 down:NO];
        usleep(20000);
        [self _sendKeyOnce:0xE3 down:NO];
        usleep(300000);
        if (saved) {
            NSString *clipBack = [saved copy];
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2.5 * NSEC_PER_SEC)), _q, ^{
                XCSimctl(@[@"pbcopy", self->_udid], clipBack, 10);
            });
        }
        return @{@"ok": @YES, @"typed": @0, @"pastedCount": @(txt.length), @"usedPaste": @YES};
    }
    if (txt.length == 0) {
        return @{@"ok": @YES, @"typed": @0, @"pastedCount": @0, @"usedPaste": @NO};
    }
    __block NSUInteger typed = 0;
    __block NSUInteger pastedCount = 0;
    __block BOOL usedPaste = NO;
    __block NSString *savedClip = nil;

    NSMutableString *asciiBuf = [NSMutableString string];
    NSMutableString *nonAsciiBuf = [NSMutableString string];

    void (^flushAscii)(void) = ^{
        if (asciiBuf.length) {
            [self _sendAsciiRun:asciiBuf typed:&typed];
            [asciiBuf setString:@""];
        }
    };
    void (^flushPaste)(void) = ^{
        if (!nonAsciiBuf.length) return;
        if (!savedClip) {
            XCProcResult *pr = XCSimctl(@[@"pbpaste", _udid], nil, 10);
            if (pr.rc == 0) savedClip = [pr.outString copy];
        }
        XCSimctl(@[@"pbcopy", _udid], nonAsciiBuf, 10);
        usleep(120000);
        [self _sendKeyOnce:0xE3 down:YES];
        usleep(25000);
        [self _sendKeyOnce:0x19 down:YES];
        usleep(35000);
        [self _sendKeyOnce:0x19 down:NO];
        usleep(20000);
        [self _sendKeyOnce:0xE3 down:NO];
        usedPaste = YES;
        pastedCount += nonAsciiBuf.length;
        [nonAsciiBuf setString:@""];
        usleep(260000);
    };

    for (NSUInteger i = 0; i < txt.length; i++) {
        unichar ch = [txt characterAtIndex:i];
        BOOL sh = NO;
        uint32_t u = (ch < 128) ? XCKeyForChar(ch, &sh) : 0;
        if (u != 0) {
            if (nonAsciiBuf.length) flushPaste();
            [asciiBuf appendFormat:@"%C", ch];
        } else {
            if (asciiBuf.length) flushAscii();
            [nonAsciiBuf appendFormat:@"%C", ch];
        }
    }
    if (nonAsciiBuf.length) flushPaste();
    if (asciiBuf.length) flushAscii();

    if (usedPaste && savedClip != nil) {
        NSString *clipBack = [savedClip copy];
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2.5 * NSEC_PER_SEC)), _q, ^{
            XCSimctl(@[@"pbcopy", self->_udid], clipBack, 10);
        });
    }
    return @{@"ok": @YES, @"typed": @(typed), @"pastedCount": @(pastedCount), @"usedPaste": @(usedPaste), @"skipped": @[]};
}

- (NSDictionary *)_keyBody:(NSDictionary *)body {
    id uv = body[@"usage"] ?: body[@"key"] ?: body[@"keyCode"];
    uint32_t usage = 0;
    BOOL needShift = NO;

    static NSDictionary *named = nil;
    static dispatch_once_t onceTok;
    dispatch_once(&onceTok, ^{
        named = @{
            @"enter": @0x28, @"return": @0x28, @"space": @0x2C,
            @"backspace": @0x2A, @"delete": @0x2A, @"deleteforward": @0x4C, @"forwarddelete": @0x4C,
            @"tab": @0x2B, @"escape": @0x29, @"esc": @0x29,
            @"arrowup": @0x52, @"up": @0x52, @"arrowdown": @0x51, @"down": @0x51,
            @"arrowleft": @0x50, @"left": @0x50, @"arrowright": @0x4F, @"right": @0x4F,
            @"home": @0x4A, @"end": @0x4D, @"pageup": @0x4B, @"pagedown": @0x4E,
            @"shift": @0xE1, @"cmd": @0xE3, @"command": @0xE3, @"gui": @0xE3, @"meta": @0xE3,
            @"alt": @0xE2, @"option": @0xE2, @"ctrl": @0xE0, @"control": @0xE0, @"capslock": @0x39,
            @"f1": @0x3A, @"f2": @0x3B, @"f3": @0x3C, @"f4": @0x3D, @"f5": @0x3E, @"f6": @0x3F,
            @"f7": @0x40, @"f8": @0x41, @"f9": @0x42, @"f10": @0x43, @"f11": @0x44, @"f12": @0x45
        };
    });

    if ([uv isKindOfClass:[NSNumber class]]) {
        usage = [uv unsignedIntValue];
    } else if ([uv isKindOfClass:[NSString class]]) {
        NSString *orig = (NSString *)uv;
        NSString *s = [orig.lowercaseString stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceCharacterSet]];
        if ([s hasPrefix:@"0x"]) {
            usage = (uint32_t)strtoul(s.UTF8String, NULL, 16);
        } else if (named[s]) {
            usage = [named[s] unsignedIntValue];
        } else if (s.length == 1) {
            BOOL sh = NO;
            uint32_t u = XCKeyForChar((unichar)[orig characterAtIndex:0], &sh);
            usage = u;
            if (sh) needShift = YES;
        } else {
            usage = (uint32_t)[s intValue];
        }
    }
    if (usage == 0) return @{@"ok": @NO, @"error": @"usage or valid key required"};

    NSMutableArray<NSNumber *> *mods = [NSMutableArray array];
    if (body[@"shift"]) {
        if ([body[@"shift"] boolValue] || needShift) needShift = YES;
    }
    if (needShift) [mods addObject:@0xE1];
    id mv = body[@"modifiers"] ?: body[@"modifier"];
    NSMutableArray *modNames = [NSMutableArray array];
    if ([mv isKindOfClass:[NSArray class]]) {
        for (id m in (NSArray *)mv) [modNames addObject:[[m description] lowercaseString]];
    } else if ([mv isKindOfClass:[NSString class]]) {
        for (NSString *part in [(NSString *)mv componentsSeparatedByCharactersInSet:[NSCharacterSet characterSetWithCharactersInString:@", +"]]) {
            if (part.length) [modNames addObject:part.lowercaseString];
        }
    }
    if ([body[@"cmd"] boolValue] || [body[@"command"] boolValue]) [modNames addObject:@"cmd"];
    if ([body[@"alt"] boolValue] || [body[@"option"] boolValue]) [modNames addObject:@"alt"];
    if ([body[@"ctrl"] boolValue] || [body[@"control"] boolValue]) [modNames addObject:@"ctrl"];
    for (NSString *mn in modNames) {
        uint32_t mu = 0;
        if ([mn isEqualToString:@"shift"]) mu = 0xE1;
        else if ([mn isEqualToString:@"cmd"] || [mn isEqualToString:@"command"] || [mn isEqualToString:@"meta"]) mu = 0xE3;
        else if ([mn isEqualToString:@"alt"] || [mn isEqualToString:@"option"]) mu = 0xE2;
        else if ([mn isEqualToString:@"ctrl"] || [mn isEqualToString:@"control"]) mu = 0xE0;
        if (mu) {
            NSNumber *wrapped = @(mu);
            if (![mods containsObject:wrapped]) [mods addObject:wrapped];
        }
    }

    [self _hwKbd];
    BOOL ok = NO;
    if (body[@"down"] != nil) {
        ok = [self _sendKeyOnce:usage down:[body[@"down"] boolValue]];
        return @{@"ok": @(ok), @"usage": @(usage)};
    }
    for (NSNumber *m in mods) { [self _sendKeyOnce:m.unsignedIntValue down:YES]; usleep(12000); }
    BOOL kd = [self _sendKeyOnce:usage down:YES];
    usleep(22000);
    BOOL ku = [self _sendKeyOnce:usage down:NO];
    for (NSInteger i = (NSInteger)mods.count - 1; i >= 0; i--) {
        usleep(12000);
        [self _sendKeyOnce:[mods[(NSUInteger)i] unsignedIntValue] down:NO];
    }
    ok = kd && ku;
    return @{@"ok": @(ok), @"usage": @(usage)};
}

- (NSDictionary *)_inputBody:(NSDictionary *)body {
    NSString *type = [[body[@"type"] description] lowercaseString];
    if (!type) type = @"";
    if ([type isEqualToString:@"request_keyframe"] || [type isEqualToString:@"keyframe"]) {
        [XCInputEngine requestKeyframe:_udid];
        return @{@"ok": @YES};
    }
    if ([type isEqualToString:@"ping"]) {
        return @{@"ok": @YES};
    }
    if ([type isEqualToString:@"reset_hid"]) {
        [self resetClient];
        return @{@"ok": @YES};
    }
    if ([type isEqualToString:@"tap"]) {
        double x = 0.5, y = 0.5;
        XCParseNormPoint(body, &x, &y, 0.5, 0.5);
        return [self tapAtXY:x y:y];
    }
    if ([type isEqualToString:@"touch"]) {
        double x = 0.5, y = 0.5;
        XCParseNormPoint(body, &x, &y, 0.5, 0.5);
        NSString *act = [[body[@"action"] description] lowercaseString];
        int32_t mt = 6;
        if ([act isEqualToString:@"down"] || [act isEqualToString:@"start"] || [act isEqualToString:@"began"]) mt = 1;
        else if ([act isEqualToString:@"up"] || [act isEqualToString:@"end"] || [act isEqualToString:@"cancel"]) mt = 2;
        if (mt == 1) {
            if (_touchActive) mt = 6;
            else _touchActive = YES;
        } else if (mt == 2) {
            if (!_touchActive) return @{@"ok": @YES, @"ignored": @YES};
            _touchActive = NO;
        } else {
            if (!_touchActive) return @{@"ok": @YES, @"ignored": @YES};
        }
        double rx = x, ry = y;
        XCMapUprightToRawInput(_udid, &rx, &ry);
        BOOL ok = [self _emitTouchRawSmartX1:rx y1:ry x2:rx y2:ry has2:NO type:mt edge:0];
        return @{@"ok": @(ok)};
    }
    if ([type isEqualToString:@"touches"] || [type isEqualToString:@"multitouch"]) {
        NSArray *fingers = [body[@"fingers"] isKindOfClass:[NSArray class]] ? body[@"fingers"] : @[];
        BOOL down = body[@"down"] != nil ? [body[@"down"] boolValue] : YES;
        BOOL ok = [self touchesList:fingers down:down];
        if (ok) return @{@"ok": @YES, @"count": @(fingers.count)};
        return @{@"ok": @NO, @"count": @(fingers.count), @"error": self.lastHIDError ?: @"touches failed"};
    }
    if ([type isEqualToString:@"swipe"] || [type isEqualToString:@"flick"]) {
        return [self _swipeParams:body];
    }
    if ([type isEqualToString:@"scroll"]) {
        double dx = body[@"dx"] ? [body[@"dx"] doubleValue] : 0.0;
        double dy = body[@"dy"] ? [body[@"dy"] doubleValue] : 0.0;
        double sx = body[@"x"] ? [body[@"x"] doubleValue] : 0.5;
        double sy = body[@"y"] ? [body[@"y"] doubleValue] : 0.5;
        return [self _queueNativeScrollDX:dx dy:dy px:sx py:sy];
    }
    if ([type isEqualToString:@"key"]) return [self _keyBody:body];
    if ([type isEqualToString:@"text"]) return [self _textBody:body];
    if ([type isEqualToString:@"button"]) {
        NSString *b = [body[@"button"] isKindOfClass:[NSString class]] ? body[@"button"] : (body[@"name"] ?: @"");
        return [self _btnRaw:b];
    }
    if ([type isEqualToString:@"rotate"]) {
        return [self _rot:body[@"orientation"] ?: body[@"direction"]];
    }
    if ([type isEqualToString:@"hid"]) {
        uint32_t page = body[@"page"] ? [body[@"page"] unsignedIntValue] : 0x0c;
        uint32_t usage = body[@"usage"] ? [body[@"usage"] unsignedIntValue] : 0x30;
        XCResolveHIDSymbols();
        if (!gHidArbFn) return @{@"ok": @NO, @"error": @"HIDArbitrary missing"};
        BOOL down = body[@"phase"] ? ([[body[@"phase"] description] isEqualToString:@"down"] || [body[@"phase"] intValue] == 1) : YES;
        BOOL ok = NO;
        if (down) ok = [self sendRaw:gHidArbFn(0x32, page, usage, 1)];
        else ok = [self sendRaw:gHidArbFn(0x32, page, usage, 2)];
        return @{@"ok": @(ok)};
    }
    return @{@"ok": @NO, @"error": [NSString stringWithFormat:@"unknown input type: %@", type]};
}

- (NSDictionary *)handleInput:(NSDictionary *)body {
    if (![body isKindOfClass:[NSDictionary class]]) {
        return @{@"ok": @NO, @"error": @"invalid body"};
    }
    NSString *reqType = [[body[@"type"] description] lowercaseString] ?: @"";
    if ([reqType isEqualToString:@"request_keyframe"] || [reqType isEqualToString:@"keyframe"]) {
        [XCInputEngine requestKeyframe:_udid];
        return @{@"ok": @YES};
    }
    dispatch_queue_t q = XCTouchRoutedType(reqType) ? _touchQ : _q;
    __block NSDictionary *res = nil;
    dispatch_sync(q, ^{
        res = [self _inputBody:body];
    });
    if (![res isKindOfClass:[NSDictionary class]]) return @{@"ok": @NO, @"error": @"empty result"};
    if ([res[@"missing"] boolValue]) return @{@"ok": @NO, @"missing": @YES, @"error": res[@"error"] ?: @"unknown"};
    return res;
}

- (void)handleInputAsync:(NSDictionary *)body {
    if (![body isKindOfClass:[NSDictionary class]]) return;
    NSString *reqType = [[body[@"type"] description] lowercaseString] ?: @"";
    if ([reqType isEqualToString:@"request_keyframe"] || [reqType isEqualToString:@"keyframe"]) {
        [XCInputEngine requestKeyframe:_udid];
        return;
    }
    dispatch_queue_t q = XCTouchRoutedType(reqType) ? _touchQ : _q;
    dispatch_async(q, ^{
        @autoreleasepool {
            (void)[self _inputBody:body];
        }
    });
}

- (NSDictionary *)tapAtX:(CGFloat)x y:(CGFloat)y {
    __block NSDictionary *r = nil;
    dispatch_sync(_touchQ, ^{ r = [self tapAtXY:x y:y]; });
    return r ?: @{@"ok": @NO};
}

- (NSDictionary *)swipeFromX1:(CGFloat)x1 y1:(CGFloat)y1 toX2:(CGFloat)x2 y2:(CGFloat)y2 durationMs:(double)durationMs edge:(uint32_t)edge {
    __block NSDictionary *r = nil;
    dispatch_sync(_touchQ, ^{ r = [self _sw:x1 y1:y1 x2:x2 y2:y2 dur:durationMs edge:edge]; });
    return r ?: @{@"ok": @NO};
}

- (NSDictionary *)pressButton:(NSString *)name error:(NSString **)errOut {
    __block NSDictionary *r = nil;
    dispatch_sync(_touchQ, ^{ r = [self _btnRaw:name]; });
    if (![r[@"ok"] boolValue]) {
        if (errOut) *errOut = r[@"error"] ?: @"button failed";
        if (r[@"missing"]) return @{@"ok": @NO, @"missing": @YES, @"error": r[@"error"] ?: @"unknown"};
    }
    return r ?: @{@"ok": @NO};
}

- (NSDictionary *)rotateToOrientation:(id)orientation {
    __block NSDictionary *r = nil;
    dispatch_sync(_q, ^{ r = [self _rot:orientation]; });
    return r ?: @{@"ok": @NO};
}

- (BOOL)ensureHardwareKeyboard {
    __block BOOL ok = NO;
    dispatch_sync(_q, ^{ ok = [self _hwKbd]; });
    return ok;
}

- (NSDictionary *)tapAtXY:(double)x y:(double)y {
    [self _waitTouchGapMs:17.0];
    BOOL ok1 = [self mX:x y:y t:1 e:0];
    if (!ok1) return @{@"ok": @NO, @"error": self.lastHIDError ?: @"tap failed"};
    usleep(50000);
    [self _waitTouchGapMs:17.0];
    BOOL ok2 = [self mX:x y:y t:2 e:0];
    return @{@"ok": @(ok2)};
}

@end
