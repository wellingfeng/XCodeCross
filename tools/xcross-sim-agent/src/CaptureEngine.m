#import "CaptureEngine.h"
#import "ObjCGuard.h"
#import "SimCommon.h"

#import <CoreMedia/CoreMedia.h>
#import <CoreVideo/CoreVideo.h>
#import <CoreGraphics/CoreGraphics.h>
#import <ImageIO/ImageIO.h>
#import <IOSurface/IOSurfaceRef.h>
#import <VideoToolbox/VideoToolbox.h>
#import <VideoToolbox/VTUtilities.h>
#import <Accelerate/Accelerate.h>
#import <stdatomic.h>
#import <dlfcn.h>

#pragma clang diagnostic ignored "-Wdeprecated-declarations"

static NSMutableDictionary<NSString *, XCFrameSource *> *g_sources = nil;
static NSLock *g_sourcesLock = nil;

@interface XCFrameSource () {
    dispatch_queue_t _q;
    dispatch_queue_t _cbQ;
    NSMutableArray *_descriptors;
    NSMutableArray *_descUUIDs;
    id _io;
    CVPixelBufferPoolRef _pool;
    int _poolW;
    int _poolH;
    CVPixelBufferPoolRef _streamPool;
    int _streamPoolW;
    int _streamPoolH;
    CVPixelBufferRef _latestPB;
    CVPixelBufferRef _streamPB;
    uint64_t _streamPBGen;
    int _streamPBW;
    int _streamPBH;
    NSData *_streamJpgCache;
    uint64_t _streamJpgGen;
    int _streamJpgW;
    CGFloat _streamJpgQuality;
    NSLock *_pbLock;
    NSCondition *_frameCond;
    NSLock *_wireLock;
    dispatch_source_t _idleTimer;
    BOOL _wired;
    uint32_t _capturePendingFlag;
    CGFloat _bitrate;
    int _lastAppliedRotateQ;
}
@property (nonatomic, readwrite, copy) NSString *udid;
@property (nonatomic, strong, readwrite) NSObject *device;
@property (atomic) uint64_t genCounter;
@property (atomic) int activeDescIdx;
@property (atomic) uint64_t surfaceID;
@property (atomic) uint64_t surfaceSeed;
@property (atomic) uint64_t totalCaptures;
@property (atomic) int width;
@property (atomic) int height;
@property (atomic, copy) NSString *lastError;
@property (atomic) NSTimeInterval lastWireAt;
@end

@implementation XCFrameSource

+ (void)initialize {
    if (self == [XCFrameSource class]) {
        g_sources = [NSMutableDictionary dictionary];
        g_sourcesLock = [[NSLock alloc] init];
    }
}

+ (instancetype)sharedForUDID:(NSString *)udid {
    [g_sourcesLock lock];
    XCFrameSource *s = g_sources[udid];
    if (!s) {
        NSObject *dev = XCDeviceForUDID(udid);
        if (!dev) {
            [g_sourcesLock unlock];
            return nil;
        }
        s = [[XCFrameSource alloc] initWithUDID:udid device:dev];
        g_sources[udid] = s;
    }
    [g_sourcesLock unlock];
    return s;
}

+ (void)invalidateForUDID:(NSString *)udid {
    [g_sourcesLock lock];
    XCFrameSource *s = g_sources[udid];
    [g_sources removeObjectForKey:udid];
    [g_sourcesLock unlock];
    if (s) [s stop];
}

- (instancetype)initWithUDID:(NSString *)udid device:(NSObject *)dev {
    self = [super init];
    if (self) {
        _udid = [udid copy];
        _device = dev;
        NSString *label = [NSString stringWithFormat:@"xc.capture.%@", [udid substringToIndex:MIN(8, udid.length)]];
        _q = dispatch_queue_create(label.UTF8String, DISPATCH_QUEUE_SERIAL);
        NSString *cbLabel = [label stringByAppendingString:@".cb"];
        _cbQ = dispatch_queue_create(cbLabel.UTF8String, DISPATCH_QUEUE_SERIAL);
        _descriptors = [NSMutableArray array];
        _descUUIDs = [NSMutableArray array];
        _pbLock = [[NSLock alloc] init];
        _frameCond = [[NSCondition alloc] init];
        _wireLock = [[NSLock alloc] init];
        _pool = NULL;
        _poolW = 0;
        _poolH = 0;
        _streamPool = NULL;
        _streamPoolW = 0;
        _streamPoolH = 0;
        _latestPB = NULL;
        _streamPB = NULL;
        _streamPBGen = 0;
        _streamPBW = 0;
        _streamPBH = 0;
        _streamJpgCache = nil;
        _streamJpgGen = 0;
        _streamJpgW = 0;
        _streamJpgQuality = 0;
        _activeDescIdx = 0;
        _genCounter = 0;
        _totalCaptures = 0;
        _lastError = @"";
        _lastAppliedRotateQ = -1;
    }
    return self;
}

- (void)dealloc {
    [self stop];
    if (_latestPB) CVPixelBufferRelease(_latestPB);
    if (_streamPB) CVPixelBufferRelease(_streamPB);
    if (_pool) CVPixelBufferPoolRelease(_pool);
    if (_streamPool) CVPixelBufferPoolRelease(_streamPool);
}

- (BOOL)_ensureStreamPoolForWidth:(int)w height:(int)h {
    if (_streamPool && _streamPoolW == w && _streamPoolH == h) return YES;
    if (_streamPool) {
        CVPixelBufferPoolRelease(_streamPool);
        _streamPool = NULL;
    }
    NSDictionary *attrs = @{
        (id)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_32BGRA),
        (id)kCVPixelBufferWidthKey: @(w),
        (id)kCVPixelBufferHeightKey: @(h),
        (id)kCVPixelBufferIOSurfacePropertiesKey: @{},
        (id)kCVPixelBufferPoolMinimumBufferCountKey: @(10),
    };
    CVPixelBufferPoolRef p = NULL;
    CVReturn r = CVPixelBufferPoolCreate(kCFAllocatorDefault, NULL, (__bridge CFDictionaryRef)attrs, &p);
    if (r != kCVReturnSuccess || !p) return NO;
    _streamPool = p;
    _streamPoolW = w;
    _streamPoolH = h;
    return YES;
}

- (BOOL)_ensurePoolForWidth:(int)w height:(int)h {
    if (_pool && _poolW == w && _poolH == h) return YES;
    if (_pool) {
        CVPixelBufferPoolRelease(_pool);
        _pool = NULL;
    }
    NSDictionary *attrs = @{
        (id)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_32BGRA),
        (id)kCVPixelBufferWidthKey: @(w),
        (id)kCVPixelBufferHeightKey: @(h),
        (id)kCVPixelBufferIOSurfacePropertiesKey: @{},
        (id)kCVPixelBufferPoolMinimumBufferCountKey: @(8),
    };
    CVPixelBufferPoolRef p = NULL;
    CVReturn r = CVPixelBufferPoolCreate(kCFAllocatorDefault, NULL, (__bridge CFDictionaryRef)attrs, &p);
    if (r != kCVReturnSuccess || !p) return NO;
    _pool = p;
    _poolW = w;
    _poolH = h;
    return YES;
}

- (NSArray *)_findDescriptors {
    NSMutableArray *out = [NSMutableArray array];
    @try {
        id io = XCKVC(self.device, @"io");
        if (!io) io = XCMsg0(self.device, @"io");
        if (!io) {
            self.lastError = @"device io nil";
            return out;
        }
        _io = io;
        XCInvokeVoidSel(io, @"updateIOPorts");
        NSArray *ports = XCKVC(io, @"deviceIOPorts");
        if (![ports isKindOfClass:[NSArray class]]) {
            self.lastError = @"deviceIOPorts not array";
            return out;
        }
        NSMutableArray *fbOnly = [NSMutableArray array];
        NSMutableArray *allFbCapable = [NSMutableArray array];
        for (id port in ports) {
            NSString *pid = [[XCKVC(port, @"portIdentifier") description] ?: @"" lowercaseString];
            id desc = XCKVC(port, @"descriptor");
            if (!desc) desc = XCMsg0(port, @"descriptor");
            if (!desc) continue;
            if (![desc respondsToSelector:NSSelectorFromString(@"framebufferSurface")]) continue;
            [allFbCapable addObject:desc];
            if ([pid containsString:@"framebuffer.display"] || [pid containsString:@"display"]) {
                [fbOnly addObject:desc];
            }
        }
        [out addObjectsFromArray:(fbOnly.count ? fbOnly : allFbCapable)];
    } @catch (NSException *e) {
        self.lastError = [NSString stringWithFormat:@"findDescriptors exc: %@", e.reason];
    }
    return out;
}

- (void)_unwireLocked {
    SEL unreg = NSSelectorFromString(@"unregisterScreenCallbacksWithUUID:");
    for (NSUInteger i = 0; i < _descriptors.count && i < _descUUIDs.count; i++) {
        id d = _descriptors[i];
        NSUUID *u = _descUUIDs[i];
        @try {
            if ([d respondsToSelector:unreg]) {
                typedef void (*Fn)(id, SEL, NSUUID *);
                ((Fn)[d methodForSelector:unreg])(d, unreg, u);
            }
        } @catch (__unused NSException *e) {}
    }
    [_descriptors removeAllObjects];
    [_descUUIDs removeAllObjects];
    _wired = NO;
    if (_idleTimer) {
        dispatch_source_cancel(_idleTimer);
        _idleTimer = nil;
    }
}

- (BOOL)_wireLocked {
    [_wireLock lock];
    @try {
        [self _unwireLocked];
        NSArray *descs = [self _findDescriptors];
        if (!descs.count) {
            self.lastWireAt = [NSDate date].timeIntervalSince1970;
            self.lastError = self.lastError.length ? self.lastError : @"no framebuffer descriptors";
            [_wireLock unlock];
            return NO;
        }
        __weak XCFrameSource *weakSelf = self;
        SEL reg = NSSelectorFromString(@"registerScreenCallbacksWithUUID:callbackQueue:frameCallback:surfacesChangedCallback:propertiesChangedCallback:");
        for (NSUInteger i = 0; i < descs.count; i++) {
            id d = descs[i];
            if (![d respondsToSelector:reg]) continue;
            NSUUID *u = [NSUUID UUID];
            NSUInteger idx = [_descriptors count];
            dispatch_block_t frameCb = ^(void) {
                XCFrameSource *s = weakSelf;
                if (!s) return;
                s.activeDescIdx = (int)idx;
                [s _scheduleCapture];
            };
            dispatch_block_t surfCb = ^(void) {
                XCFrameSource *s = weakSelf;
                if (!s) return;
                [s _scheduleCapture];
            };
            typedef void (*RegFn)(id, SEL, NSUUID *, dispatch_queue_t, id, id, id);
            @try {
                ((RegFn)[d methodForSelector:reg])(d, reg, u, _cbQ, [frameCb copy], [surfCb copy], [surfCb copy]);
                [_descriptors addObject:d];
                [_descUUIDs addObject:u];
            } @catch (NSException *e) {
                self.lastError = [NSString stringWithFormat:@"register exc: %@", e.reason];
            }
        }
        _wired = _descriptors.count > 0;
        self.lastWireAt = [NSDate date].timeIntervalSince1970;
        if (_wired) {
            XCRegisterOrientationTracking(self.udid);
            _idleTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, _q);
            dispatch_source_set_timer(_idleTimer, dispatch_time(DISPATCH_TIME_NOW, 33 * NSEC_PER_MSEC), 33 * NSEC_PER_MSEC, 5 * NSEC_PER_MSEC);
            __weak XCFrameSource *ws2 = self;
            dispatch_source_set_event_handler(_idleTimer, ^{
                XCFrameSource *s = ws2;
                if (!s) return;
                [s _scheduleCapture];
            });
            dispatch_resume(_idleTimer);
        }
        [_wireLock unlock];
        [self _captureNow];
        return _wired;
    } @catch (NSException *e) {
        self.lastError = [NSString stringWithFormat:@"wire exc: %@", e.reason];
        [_wireLock unlock];
        return NO;
    }
}

- (BOOL)start {
    [_wireLock lock];
    BOOL need = !_wired;
    [_wireLock unlock];
    if (need) return [self _wireLocked];
    return YES;
}

- (void)stop {
    [_wireLock lock];
    [self _unwireLocked];
    [_wireLock unlock];
}

- (void)_scheduleCapture {
    @synchronized (self) {
        if (_capturePendingFlag > 0) return;
        _capturePendingFlag = 1;
    }
    __weak XCFrameSource *ws = self;
    dispatch_async(_q, ^{
        XCFrameSource *s = ws;
        if (!s) return;
        @synchronized (s) { s->_capturePendingFlag = 0; }
        [s _captureNow];
    });
}

static void *XCRawSurface(id desc) {
    SEL sel = NSSelectorFromString(@"framebufferSurface");
    if (!desc || ![desc respondsToSelector:sel]) return NULL;
    return ((void *(*)(id, SEL))[desc methodForSelector:sel])(desc, sel);
}

- (void)_captureNow {
    if (!_descriptors.count) {
        NSTimeInterval now = [NSDate date].timeIntervalSince1970;
        [_wireLock lock];
        BOOL needWire = !_wired && (now - self.lastWireAt > 1.0);
        [_wireLock unlock];
        if (needWire) [self _wireLocked];
        return;
    }

    IOSurfaceRef chosen = NULL;
    int chosenIdx = -1;
    size_t bestArea = 0;
    CGSize ns = XCDeviceMainScreenSize(self.device);
    CGFloat scale = XCDeviceScreenScale(self.device);
    int nw = (int)round(ns.width);
    int nh = (int)round(ns.height);
    if (nw > 0 && nw < 1000 && scale > 1.0) { nw = (int)round(ns.width * scale); nh = (int)round(ns.height * scale); }

    int activeIdx = self.activeDescIdx;
    NSMutableArray *order = [NSMutableArray array];
    if (activeIdx >= 0 && activeIdx < (int)_descriptors.count) [order addObject:@(activeIdx)];
    for (int i = 0; i < (int)_descriptors.count; i++) {
        if (i != activeIdx) [order addObject:@(i)];
    }

    for (NSNumber *n in order) {
        int i = n.intValue;
        IOSurfaceRef s = (IOSurfaceRef)XCRawSurface(_descriptors[i]);
        if (!s) continue;
        size_t sw = IOSurfaceGetWidth(s);
        size_t sh = IOSurfaceGetHeight(s);
        if (sw == 0 || sh == 0) continue;
        size_t area = sw * sh;
        BOOL sizeMatch = (sw == (size_t)nw && sh == (size_t)nh) || (sw == (size_t)nh && sh == (size_t)nw);
        if (!chosen) {
            chosen = s;
            chosenIdx = i;
            bestArea = area;
            if (sizeMatch) {
                // Prefer native-size match on active descriptor first; break if active itself matches.
                if (i == activeIdx) break;
                continue;
            }
            continue;
        }
        size_t cw = IOSurfaceGetWidth(chosen);
        size_t ch = IOSurfaceGetHeight(chosen);
        BOOL chosenMatch = (cw == (size_t)nw && ch == (size_t)nh) || (cw == (size_t)nh && ch == (size_t)nw);
        if (!chosenMatch && sizeMatch) {
            chosen = s;
            chosenIdx = i;
            bestArea = area;
        } else if (chosenMatch && sizeMatch && i == activeIdx) {
            chosen = s;
            chosenIdx = i;
            bestArea = area;
            break;
        } else if (!chosenMatch && !sizeMatch && area > bestArea) {
            chosen = s;
            chosenIdx = i;
            bestArea = area;
        }
    }

    if (!chosen) {
        NSTimeInterval now = [NSDate date].timeIntervalSince1970;
        [_wireLock lock];
        BOOL rewire = (now - self.lastWireAt > 2.0);
        [_wireLock unlock];
        if (rewire) [self _wireLocked];
        return;
    }

    uint64_t sid = IOSurfaceGetID(chosen);
    typedef uint32_t (*SeedFn)(IOSurfaceRef);
    static SeedFn seedFn = NULL;
    static BOOL seedFnResolved = NO;
    if (!seedFnResolved) { seedFn = (SeedFn)dlsym(RTLD_DEFAULT, "IOSurfaceGetSeed"); seedFnResolved = YES; }
    static uint64_t fallbackSeed = 1;
    uint64_t seed = seedFn ? (uint64_t)seedFn(chosen) : (fallbackSeed++);
    size_t w = IOSurfaceGetWidth(chosen);
    size_t h = IOSurfaceGetHeight(chosen);

    int rq = XCCurrentRotateCCWQuarters(self.udid);
    if (self.totalCaptures > 0 && sid == self.surfaceID && seed == self.surfaceSeed && rq == _lastAppliedRotateQ) {
        return;
    }

    NSDictionary *pbAttrs = @{
        (id)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_32BGRA),
        (id)kCVPixelBufferIOSurfacePropertiesKey: @{},
    };
    CVPixelBufferRef srcPB = NULL;
    CVReturn cr = CVPixelBufferCreateWithIOSurface(kCFAllocatorDefault, chosen, (__bridge CFDictionaryRef)pbAttrs, &srcPB);
    if (cr != kCVReturnSuccess || !srcPB) {
        self.lastError = [NSString stringWithFormat:@"CVPixelBufferCreateWithIOSurface failed %d", cr];
        return;
    }

    size_t pw = CVPixelBufferGetWidth(srcPB);
    size_t ph = CVPixelBufferGetHeight(srcPB);
    int dstW = (rq % 2 == 1) ? (int)ph : (int)pw;
    int dstH = (rq % 2 == 1) ? (int)pw : (int)ph;

    if (![self _ensurePoolForWidth:dstW height:dstH]) {
        CVPixelBufferRelease(srcPB);
        self.lastError = @"pool create failed";
        return;
    }

    CVPixelBufferRef dstPB = NULL;
    cr = CVPixelBufferPoolCreatePixelBuffer(kCFAllocatorDefault, _pool, &dstPB);
    if (cr != kCVReturnSuccess || !dstPB) {
        CVPixelBufferRelease(srcPB);
        self.lastError = [NSString stringWithFormat:@"pool alloc failed %d", cr];
        return;
    }

    CVPixelBufferLockBaseAddress(srcPB, kCVPixelBufferLock_ReadOnly);
    CVPixelBufferLockBaseAddress(dstPB, 0);
    size_t sbpr = CVPixelBufferGetBytesPerRow(srcPB);
    size_t dbpr = CVPixelBufferGetBytesPerRow(dstPB);
    size_t rowBytes = MIN(MIN(sbpr, dbpr), pw * 4);
    uint8_t *sBase = (uint8_t *)CVPixelBufferGetBaseAddress(srcPB);
    uint8_t *dBase = (uint8_t *)CVPixelBufferGetBaseAddress(dstPB);
    if (sBase && dBase) {
        if (rq == 0) {
            size_t copyRows = MIN(ph, (size_t)dstH);
            for (size_t y = 0; y < copyRows; y++) {
                memcpy(dBase + y * dbpr, sBase + y * sbpr, rowBytes);
            }
        } else {
            vImage_Buffer srcB = {(void *)sBase, (vImagePixelCount)ph, (vImagePixelCount)pw, sbpr};
            vImage_Buffer dstB = {(void *)dBase, (vImagePixelCount)dstH, (vImagePixelCount)dstW, dbpr};
            uint8_t bg[4] = {0, 0, 0, 255};
            vImageRotate90_ARGB8888(&srcB, &dstB, (uint8_t)rq, bg, kvImageNoFlags);
        }
    }
    CVPixelBufferUnlockBaseAddress(dstPB, 0);
    CVPixelBufferUnlockBaseAddress(srcPB, kCVPixelBufferLock_ReadOnly);
    CVPixelBufferRelease(srcPB);

    [_pbLock lock];
    CVPixelBufferRef old = _latestPB;
    _latestPB = dstPB;
    [_pbLock unlock];
    if (old) CVPixelBufferRelease(old);

    self.width = dstW;
    self.height = dstH;
    _lastAppliedRotateQ = rq;
    self.surfaceID = sid;
    self.surfaceSeed = seed;
    self.totalCaptures = self.totalCaptures + 1;
    self.genCounter = self.genCounter + 1;
    [_frameCond lock];
    [_frameCond broadcast];
    [_frameCond unlock];
}

- (CVPixelBufferRef)copyLatestPixelBufferGen:(uint64_t *)genOut {
    [_pbLock lock];
    CVPixelBufferRef pb = _latestPB ? CVPixelBufferRetain(_latestPB) : NULL;
    uint64_t g = self.genCounter;
    [_pbLock unlock];
    if (genOut) *genOut = g;
    if (!pb) {
        __weak XCFrameSource *ws = self;
        dispatch_sync(_q, ^{ [ws _captureNow]; });
        [_pbLock lock];
        pb = _latestPB ? CVPixelBufferRetain(_latestPB) : NULL;
        g = self.genCounter;
        [_pbLock unlock];
        if (genOut) *genOut = g;
    }
    return pb;
}

- (void)_waitForGenChange:(uint64_t)afterGen timeout:(NSTimeInterval)timeout {
    NSTimeInterval end = [NSDate date].timeIntervalSince1970 + timeout;
    [_frameCond lock];
    while (self.genCounter <= afterGen) {
        NSTimeInterval rem = end - [NSDate date].timeIntervalSince1970;
        if (rem <= 0) break;
        [_frameCond waitUntilDate:[NSDate dateWithTimeIntervalSinceNow:MIN(rem, 0.05)]];
    }
    [_frameCond unlock];
}

- (CVPixelBufferRef)waitForFrameAfterGen:(uint64_t)afterGen timeout:(NSTimeInterval)timeout genOut:(uint64_t *)genOut {
    [self _waitForGenChange:afterGen timeout:timeout];
    return [self copyLatestPixelBufferGen:genOut];
}

- (CVPixelBufferRef)_scaledCopyFromPB:(CVPixelBufferRef)srcPB outW:(int)outW outH:(int)outH {
    if (!srcPB || outW <= 0 || outH <= 0) return NULL;
    if (![self _ensureStreamPoolForWidth:outW height:outH]) return NULL;
    CVPixelBufferRef dstPB = NULL;
    CVReturn cr = CVPixelBufferPoolCreatePixelBuffer(kCFAllocatorDefault, _streamPool, &dstPB);
    if (cr != kCVReturnSuccess || !dstPB) return NULL;

    CVPixelBufferLockBaseAddress(srcPB, kCVPixelBufferLock_ReadOnly);
    CVPixelBufferLockBaseAddress(dstPB, 0);
    size_t sw = CVPixelBufferGetWidth(srcPB);
    size_t sh = CVPixelBufferGetHeight(srcPB);
    size_t sbpr = CVPixelBufferGetBytesPerRow(srcPB);
    size_t dbpr = CVPixelBufferGetBytesPerRow(dstPB);
    uint8_t *sBase = (uint8_t *)CVPixelBufferGetBaseAddress(srcPB);
    uint8_t *dBase = (uint8_t *)CVPixelBufferGetBaseAddress(dstPB);
    if (sBase && dBase) {
        vImage_Buffer srcB = {(void *)sBase, (vImagePixelCount)sh, (vImagePixelCount)sw, sbpr};
        vImage_Buffer dstB = {(void *)dBase, (vImagePixelCount)outH, (vImagePixelCount)outW, dbpr};
        vImageScale_ARGB8888(&srcB, &dstB, NULL, kvImageNoFlags);
    }
    CVPixelBufferUnlockBaseAddress(dstPB, 0);
    CVPixelBufferUnlockBaseAddress(srcPB, kCVPixelBufferLock_ReadOnly);
    return dstPB;
}

- (CVPixelBufferRef)copyStreamPixelBufferGen:(uint64_t *)genOut maxWidth:(int)maxWidth {
    uint64_t g = self.genCounter;
    CVPixelBufferRef src = [self copyLatestPixelBufferGen:&g];
    if (!src) {
        if (genOut) *genOut = g;
        return NULL;
    }
    if (maxWidth < 160) maxWidth = 160;
    if (maxWidth > 1920) maxWidth = 1920;
    int srcW = (int)CVPixelBufferGetWidth(src);
    int srcH = (int)CVPixelBufferGetHeight(src);
    int outW = MIN(srcW, maxWidth) & ~1;
    if (outW < 2) outW = 2;
    int outH = ((int)llround((double)srcH * (double)outW / (double)MAX(1, srcW))) & ~1;
    if (outH < 2) outH = 2;

    [_pbLock lock];
    if (_streamPB && _streamPBGen == g && _streamPBW == outW && _streamPBH == outH) {
        CVPixelBufferRef ret = CVPixelBufferRetain(_streamPB);
        [_pbLock unlock];
        CVPixelBufferRelease(src);
        if (genOut) *genOut = g;
        return ret;
    }
    CVPixelBufferRef scaled = [self _scaledCopyFromPB:src outW:outW outH:outH];
    if (scaled) {
        CVPixelBufferRef old = _streamPB;
        _streamPB = CVPixelBufferRetain(scaled);
        _streamPBGen = g;
        _streamPBW = outW;
        _streamPBH = outH;
        [_pbLock unlock];
        if (old) CVPixelBufferRelease(old);
    } else {
        [_pbLock unlock];
    }
    CVPixelBufferRelease(src);
    if (genOut) *genOut = g;
    return scaled;
}

- (CVPixelBufferRef)waitForStreamFrameAfterGen:(uint64_t)afterGen timeout:(NSTimeInterval)timeout maxWidth:(int)maxWidth genOut:(uint64_t *)genOut {
    [self _waitForGenChange:afterGen timeout:timeout];
    return [self copyStreamPixelBufferGen:genOut maxWidth:maxWidth];
}

- (NSData *)streamJPEGDataWithMaxWidth:(int)maxWidth quality:(CGFloat)quality genOut:(uint64_t *)genOut {
    uint64_t g = self.genCounter;
    CVPixelBufferRef pb = [self copyStreamPixelBufferGen:&g maxWidth:maxWidth];
    if (!pb) {
        if (genOut) *genOut = g;
        return nil;
    }
    int w = (int)CVPixelBufferGetWidth(pb);
    [_pbLock lock];
    if (_streamJpgCache && _streamJpgGen == g && _streamJpgW == w && fabs(_streamJpgQuality - quality) < 0.001) {
        NSData *cached = [_streamJpgCache copy];
        [_pbLock unlock];
        CVPixelBufferRelease(pb);
        if (genOut) *genOut = g;
        return cached;
    }
    [_pbLock unlock];

    NSData *jpg = [self _imageDataFromPixelBuffer:pb type:CFSTR("public.jpeg") quality:(quality > 0 ? quality : 0.75)];
    CVPixelBufferRelease(pb);
    if (jpg.length) {
        [_pbLock lock];
        _streamJpgCache = [jpg copy];
        _streamJpgGen = g;
        _streamJpgW = w;
        _streamJpgQuality = quality;
        [_pbLock unlock];
    }
    if (genOut) *genOut = g;
    return jpg;
}

- (NSData *)_imageDataFromPixelBuffer:(CVPixelBufferRef)pb type:(CFStringRef)utType quality:(CGFloat)quality {
    if (!pb) return nil;
    CGImageRef img = NULL;
    OSStatus st = VTCreateCGImageFromCVPixelBuffer(pb, NULL, &img);
    if (st != noErr || !img) return nil;
    NSMutableData *out = [NSMutableData data];
    CFStringRef jpegType = CFSTR("public.jpeg");
    CGImageDestinationRef dest = CGImageDestinationCreateWithData((__bridge CFMutableDataRef)out, utType, 1, NULL);
    NSData *result = nil;
    if (dest) {
        NSDictionary *opts = nil;
        if (CFStringCompare(utType, jpegType, 0) == kCFCompareEqualTo && quality > 0) {
            opts = @{(__bridge NSString *)kCGImageDestinationLossyCompressionQuality: @(quality)};
        }
        CGImageDestinationAddImage(dest, img, (__bridge CFDictionaryRef)opts);
        if (CGImageDestinationFinalize(dest)) result = [out copy];
        CFRelease(dest);
    }
    CGImageRelease(img);
    return result;
}

- (NSData *)screenshotDataOfType:(NSString *)type quality:(CGFloat)quality {
    uint64_t gen = 0;
    CVPixelBufferRef pb = [self copyLatestPixelBufferGen:&gen];
    NSData *res = nil;
    CFStringRef jpg = CFSTR("public.jpeg");
    CFStringRef png = CFSTR("public.png");
    if ([type.lowercaseString isEqualToString:@"jpeg"] || [type.lowercaseString isEqualToString:@"jpg"]) {
        res = [self _imageDataFromPixelBuffer:pb type:jpg quality:(quality > 0 ? quality : 0.92)];
    } else {
        res = [self _imageDataFromPixelBuffer:pb type:png quality:0];
    }
    if (pb) CVPixelBufferRelease(pb);
    return res;
}

- (NSDictionary *)diagnostics {
    NSMutableArray *dims = [NSMutableArray array];
    for (id d in _descriptors) {
        IOSurfaceRef s = (IOSurfaceRef)XCRawSurface(d);
        if (s) {
            [dims addObject:NSStringFromSize(NSMakeSize(IOSurfaceGetWidth(s), IOSurfaceGetHeight(s)))];
        } else {
            [dims addObject:@"nil"];
        }
    }
    return @{
        @"udid": self.udid,
        @"wired": @(_wired),
        @"descriptors": @(_descriptors.count),
        @"surfaces": dims,
        @"gen": @(self.genCounter),
        @"width": @(self.width),
        @"height": @(self.height),
        @"totalCaptures": @(self.totalCaptures),
        @"lastError": self.lastError ?: @"",
        @"rotateCCWQuarters": @(_lastAppliedRotateQ >= 0 ? _lastAppliedRotateQ : 0),
        @"orientation": XCDeviceOrientationNameString(self.udid),
    };
}

@end

@interface XCH264Encoder () {
    VTCompressionSessionRef _session;
    int _w;
    int _h;
    int64_t _bitrate;
    int32_t _fps;
    uint64_t _pts;
}
@end

@implementation XCH264Encoder

- (instancetype)initWithBitrate:(int64_t)bitrate {
    return [self initWithBitrate:bitrate fps:60];
}

- (instancetype)initWithBitrate:(int64_t)bitrate fps:(int32_t)fps {
    self = [super init];
    if (self) {
        _session = NULL;
        _w = 0;
        _h = 0;
        _bitrate = bitrate > 0 ? bitrate : 8000000;
        _fps = (fps >= 10 && fps <= 120) ? fps : 60;
        _pts = 0;
    }
    return self;
}

- (void)dealloc {
    if (_session) {
        VTCompressionSessionInvalidate(_session);
        CFRelease(_session);
        _session = NULL;
    }
}

- (BOOL)_ensureSessionForWidth:(int)w height:(int)h {
    if (_session && _w == w && _h == h) return YES;
    if (_session) {
        VTCompressionSessionInvalidate(_session);
        CFRelease(_session);
        _session = NULL;
    }
    OSStatus st = VTCompressionSessionCreate(
        kCFAllocatorDefault,
        w, h,
        kCMVideoCodecType_H264,
        NULL,
        NULL,
        NULL,
        NULL,
        NULL,
        &_session
    );
    if (st != noErr || !_session) return NO;

    VTSessionSetProperty(_session, kVTCompressionPropertyKey_RealTime, kCFBooleanTrue);
    VTSessionSetProperty(_session, kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_H264_Baseline_AutoLevel);
    VTSessionSetProperty(_session, kVTCompressionPropertyKey_YCbCrMatrix, (CFTypeRef)kCVImageBufferYCbCrMatrix_ITU_R_709_2);
    VTSessionSetProperty(_session, kVTCompressionPropertyKey_ColorPrimaries, (CFTypeRef)kCVImageBufferColorPrimaries_ITU_R_709_2);
    VTSessionSetProperty(_session, kVTCompressionPropertyKey_TransferFunction, (CFTypeRef)kCVImageBufferTransferFunction_ITU_R_709_2);
    VTSessionSetProperty(_session, kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse);
    int32_t fps = _fps;
    CFNumberRef fpsNum = CFNumberCreate(kCFAllocatorDefault, kCFNumberIntType, &fps);
    if (fpsNum) {
        VTSessionSetProperty(_session, kVTCompressionPropertyKey_ExpectedFrameRate, fpsNum);
        CFRelease(fpsNum);
    }
    CFNumberRef br = CFNumberCreate(kCFAllocatorDefault, kCFNumberSInt64Type, &_bitrate);
    if (br) {
        VTSessionSetProperty(_session, kVTCompressionPropertyKey_AverageBitRate, br);
        CFRelease(br);
    }
    int32_t maxDelay = 0;
    CFNumberRef delayNum = CFNumberCreate(kCFAllocatorDefault, kCFNumberSInt32Type, &maxDelay);
    if (delayNum) {
        VTSessionSetProperty(_session, kVTCompressionPropertyKey_MaxFrameDelayCount, delayNum);
        CFRelease(delayNum);
    }
    int32_t maxKeyInt = MAX(30, _fps * 2);
    CFNumberRef keyInt = CFNumberCreate(kCFAllocatorDefault, kCFNumberSInt32Type, &maxKeyInt);
    if (keyInt) {
        VTSessionSetProperty(_session, kVTCompressionPropertyKey_MaxKeyFrameInterval, keyInt);
        CFRelease(keyInt);
    }
    VTCompressionSessionPrepareToEncodeFrames(_session);
    _w = w;
    _h = h;
    return YES;
}

- (nullable NSDictionary *)encodePixelBuffer:(CVPixelBufferRef)pb forceKeyframe:(BOOL)forceKeyframe {
    if (!pb) return nil;
    @synchronized (self) {
        int w = (int)CVPixelBufferGetWidth(pb);
        int h = (int)CVPixelBufferGetHeight(pb);
        if (![self _ensureSessionForWidth:w height:h]) {
            return @{@"ok": @NO, @"error": @"vt_session_create_failed"};
        }
        NSDictionary *frameProps = forceKeyframe ? @{(__bridge NSString *)kVTEncodeFrameOptionKey_ForceKeyFrame: @YES} : nil;
        struct timespec tsNow;
        clock_gettime(CLOCK_MONOTONIC, &tsNow);
        int64_t ptsUs = (int64_t)tsNow.tv_sec * 1000000LL + (int64_t)(tsNow.tv_nsec / 1000);
        if (ptsUs <= (int64_t)_pts) ptsUs = (int64_t)_pts + 1000;
        _pts = (uint64_t)ptsUs;
        CMTime pts = CMTimeMake(ptsUs, 1000000);
        NSMutableDictionary *box = [NSMutableDictionary dictionary];
        box[@"status"] = @(-1);
        box[@"flags"] = @(0);
        box[@"abandoned"] = @NO;
        dispatch_semaphore_t sem = dispatch_semaphore_create(0);

        OSStatus est = VTCompressionSessionEncodeFrameWithOutputHandler(
            _session, pb, pts, kCMTimeInvalid,
            (__bridge CFDictionaryRef)frameProps,
            NULL,
            ^(OSStatus status, VTEncodeInfoFlags flags, CMSampleBufferRef sb) {
                @synchronized (box) {
                    if ([box[@"abandoned"] boolValue]) return;
                    box[@"status"] = @(status);
                    box[@"flags"] = @(flags);
                    if (sb) box[@"sample"] = (__bridge id)sb;
                }
                dispatch_semaphore_signal(sem);
            }
        );
        if (est != noErr) {
            return @{@"ok": @NO, @"error": [NSString stringWithFormat:@"encode_call_failed:%d", (int)est]};
        }
        long waited = dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.5 * NSEC_PER_SEC)));
        if (waited != 0) {
            @synchronized (box) { box[@"abandoned"] = @YES; }
            return @{@"ok": @NO, @"dropped": @YES, @"error": @"encode_timeout"};
        }
        OSStatus cbStatus = [box[@"status"] intValue];
        VTEncodeInfoFlags cbFlags = (VTEncodeInfoFlags)[box[@"flags"] unsignedIntValue];
        CMSampleBufferRef sample = NULL;
        @synchronized (box) {
            if (box[@"sample"]) {
                sample = (CMSampleBufferRef)CFRetain((__bridge CFTypeRef)box[@"sample"]);
                box[@"sample"] = nil;
            }
        }
        if (cbStatus != noErr || !sample) {
            if (sample) CFRelease(sample);
            return @{@"ok": @NO, @"dropped": @YES, @"error": [NSString stringWithFormat:@"cb_status:%d", (int)cbStatus]};
        }
        if (cbFlags & kVTEncodeInfo_FrameDropped) {
            CFRelease(sample);
            return @{@"ok": @NO, @"dropped": @YES};
        }

        BOOL isKey = NO;
        CFArrayRef atts = CMSampleBufferGetSampleAttachmentsArray(sample, false);
        if (atts && CFArrayGetCount(atts) > 0) {
            CFDictionaryRef d0 = (CFDictionaryRef)CFArrayGetValueAtIndex(atts, 0);
            if (d0) {
                id nsVal = (__bridge id)CFDictionaryGetValue(d0, kCMSampleAttachmentKey_NotSync);
                if (!nsVal || ![nsVal respondsToSelector:@selector(boolValue)] || ![nsVal boolValue]) {
                    isKey = YES;
                }
            }
        }

        NSData *avcC = nil;
        if (isKey) {
            CMFormatDescriptionRef fmt = CMSampleBufferGetFormatDescription(sample);
            if (fmt) {
                const uint8_t *sps = NULL, *pps = NULL;
                size_t spsSz = 0, ppsSz = 0;
                int nalLen = 4;
                OSStatus e1 = CMVideoFormatDescriptionGetH264ParameterSetAtIndex(fmt, 0, &sps, &spsSz, NULL, &nalLen);
                OSStatus e2 = CMVideoFormatDescriptionGetH264ParameterSetAtIndex(fmt, 1, &pps, &ppsSz, NULL, NULL);
                if (e1 == noErr && e2 == noErr && sps && spsSz >= 4 && pps && ppsSz > 0) {
                    NSMutableData *b = [NSMutableData data];
                    uint8_t hdr[6] = {0x01, sps[1], sps[2], sps[3], 0xFF, 0xE1};
                    [b appendBytes:hdr length:6];
                    uint8_t be16[2] = {(uint8_t)((spsSz >> 8) & 0xFF), (uint8_t)(spsSz & 0xFF)};
                    [b appendBytes:be16 length:2];
                    [b appendBytes:sps length:spsSz];
                    uint8_t one = 0x01;
                    [b appendBytes:&one length:1];
                    uint8_t ppsLen[2] = {(uint8_t)((ppsSz >> 8) & 0xFF), (uint8_t)(ppsSz & 0xFF)};
                    [b appendBytes:ppsLen length:2];
                    [b appendBytes:pps length:ppsSz];
                    avcC = [b copy];
                }
            }
        }

        CMBlockBufferRef bb = CMSampleBufferGetDataBuffer(sample);
        size_t total = bb ? CMBlockBufferGetDataLength(bb) : 0;
        NSMutableData *payload = total > 0 ? [NSMutableData dataWithLength:total] : [NSMutableData data];
        if (total > 0) {
            CMBlockBufferCopyDataBytes(bb, 0, total, payload.mutableBytes);
        }
        CFRelease(sample);
        return @{
            @"ok": @YES,
            @"key": @(isKey),
            @"avcc": avcC ?: [NSData data],
            @"data": payload,
        };
    }
}

@end
