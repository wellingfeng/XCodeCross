#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#import <objc/runtime.h>
#import <objc/message.h>
#import <sys/socket.h>
#import <netinet/in.h>
#import <netinet/tcp.h>
#import <arpa/inet.h>
#import <unistd.h>
#import <stdatomic.h>
#import <pthread.h>
#import <mach/mach_time.h>

static id<MTLDevice> gDevice = nil;
static dispatch_queue_t gCapQ = nil;
static NSLock *gCapLock = nil;
static dispatch_semaphore_t gDoneSem = nil;

static atomic_int gState = 0;          // 0 idle, 1 armed(frame), 2 capturing, 3 stopping
static atomic_int gScopeTime = 0;
static atomic_int gTargetFrames = 1;
static atomic_int gDoneFrames = 0;
static atomic_int gTotalCommits = 0;
static atomic_int gPresentCommits = 0;
static atomic_int gHookedMethods = 0;

static NSString *gOutPath = nil;
static NSString *gLastError = nil;
static NSDictionary *gResult = nil;
static NSNumber *gSupports = nil;
static atomic_int gGen = 0;

static NSMutableDictionary *gOrigMethods = nil;
static pthread_mutex_t gHookLock = PTHREAD_MUTEX_INITIALIZER;
static __thread int tInCommit = 0;
static __thread int tPendPresent = 0;
static __thread int tInHook = 0;

// ---- Frame Graph Runtime Recorder (xc_frame_graph.json sidecar) ----
static pthread_mutex_t gGraphLock = PTHREAD_MUTEX_INITIALIZER;
static NSMutableArray *gGraphCBs = nil;              // ordered list of CB dicts
static NSMutableArray *gGraphEncoders = nil;         // ordered list of Encoder dicts
static NSMutableDictionary *gGraphResources = nil;   // ptrKey -> resource dict
static NSMutableDictionary *gActiveCBMap = nil;      // ptrKey -> CB dict
static NSMutableDictionary *gActiveEncMap = nil;     // ptrKey -> Encoder dict
static NSMutableDictionary *gCBDebugStacks = nil;    // ptrKey -> NSMutableArray<NSString*>
static NSMutableSet *gPresentedCBs = nil;            // ptrKey of CBs that called presentDrawable:*
static int gCBSeq = 0;
static int gEncSeq = 0;
static mach_timebase_info_data_t gTimebase = {0, 0};

static void XCRehookAfterStart(void);
static NSString *XCMethodKey(Class c, SEL s);

static double XCNowUs(void) {
    if (gTimebase.denom == 0) mach_timebase_info(&gTimebase);
    uint64_t t = mach_absolute_time();
    return (double)t * (double)gTimebase.numer / (double)gTimebase.denom / 1000.0;
}

static NSString *XCPtrKey(const void *p) {
    return [NSString stringWithFormat:@"0x%lx", (unsigned long)(uintptr_t)p];
}

static NSString *XCSafeLabel(id obj) {
    if (!obj) return @"";
    @try {
        if ([obj respondsToSelector:@selector(label)]) {
            id lbl = ((id (*)(id, SEL))objc_msgSend)(obj, @selector(label));
            if ([lbl isKindOfClass:[NSString class]]) return (NSString *)lbl;
        }
    } @catch (__unused NSException *e) {}
    return @"";
}

static void XCGraphResetLocked(void) {
    gGraphCBs = [NSMutableArray array];
    gGraphEncoders = [NSMutableArray array];
    gGraphResources = [NSMutableDictionary dictionary];
    gActiveCBMap = [NSMutableDictionary dictionary];
    gActiveEncMap = [NSMutableDictionary dictionary];
    gCBDebugStacks = [NSMutableDictionary dictionary];
    gPresentedCBs = [NSMutableSet set];
    gCBSeq = 0;
    gEncSeq = 0;
}

static NSString *XCGraphRegisterTextureLocked(id<MTLTexture> tex, BOOL isDrawable) {
    if (!tex) return @"";
    NSString *key = XCPtrKey((__bridge const void *)tex);
    NSMutableDictionary *existing = gGraphResources[key];
    NSString *lbl = XCSafeLabel(tex);
    if (existing) {
        if (lbl.length > 0 && [existing[@"label"] length] == 0) existing[@"label"] = lbl;
        if (isDrawable) existing[@"isDrawable"] = @YES;
        return key;
    }
    NSUInteger w = 0, h = 0, d = 1, fmt = 0, sc = 1, mips = 1, arr = 1, sm = 0, usage = 0, ttype = 2;
    NSString *parentKey = @"";
    NSString *heapKey = @"";
    @try {
        w = tex.width;
        h = tex.height;
        d = tex.depth;
        fmt = (NSUInteger)tex.pixelFormat;
        sc = tex.sampleCount;
        mips = tex.mipmapLevelCount;
        arr = tex.arrayLength;
        sm = (NSUInteger)tex.storageMode;
        usage = (NSUInteger)tex.usage;
        ttype = (NSUInteger)tex.textureType;
        if (tex.parentTexture) {
            parentKey = XCPtrKey((__bridge const void *)tex.parentTexture);
        }
        if (tex.heap) {
            heapKey = XCPtrKey((__bridge const void *)tex.heap);
        }
    } @catch (__unused NSException *e) {}

    NSMutableDictionary *rec = [NSMutableDictionary dictionaryWithDictionary:@{
        @"id": key,
        @"kind": @"texture",
        @"label": lbl ?: @"",
        @"width": @(w),
        @"height": @(h),
        @"depth": @(d),
        @"pixelFormat": @(fmt),
        @"sampleCount": @(sc),
        @"mipmapLevelCount": @(mips),
        @"arrayLength": @(arr),
        @"storageMode": @(sm),
        @"usage": @(usage),
        @"textureType": @(ttype),
        @"parentTextureId": parentKey ?: @"",
        @"heapId": heapKey ?: @"",
        @"isDrawable": @(isDrawable)
    }];
    gGraphResources[key] = rec;
    return key;
}

static NSString *XCGraphRegisterBufferLocked(id<MTLBuffer> buf) {
    if (!buf) return @"";
    NSString *key = XCPtrKey((__bridge const void *)buf);
    NSMutableDictionary *existing = gGraphResources[key];
    NSString *lbl = XCSafeLabel(buf);
    if (existing) {
        if (lbl.length > 0 && [existing[@"label"] length] == 0) existing[@"label"] = lbl;
        return key;
    }
    NSUInteger len = 0, sm = 0;
    NSString *heapKey = @"";
    @try {
        len = buf.length;
        sm = (NSUInteger)buf.storageMode;
        if (buf.heap) heapKey = XCPtrKey((__bridge const void *)buf.heap);
    } @catch (__unused NSException *e) {}
    gGraphResources[key] = [NSMutableDictionary dictionaryWithDictionary:@{
        @"id": key,
        @"kind": @"buffer",
        @"label": lbl ?: @"",
        @"byteSize": @(len),
        @"storageMode": @(sm),
        @"heapId": heapKey ?: @""
    }];
    return key;
}

static NSString *XCGraphRegisterFenceLocked(id<MTLFence> fence) {
    if (!fence) return @"";
    NSString *key = XCPtrKey((__bridge const void *)fence);
    NSMutableDictionary *existing = gGraphResources[key];
    NSString *lbl = XCSafeLabel(fence);
    if (existing) {
        if (lbl.length > 0 && [existing[@"label"] length] == 0) existing[@"label"] = lbl;
        return key;
    }
    gGraphResources[key] = [NSMutableDictionary dictionaryWithDictionary:@{
        @"id": key,
        @"kind": @"fence",
        @"label": lbl ?: @""
    }];
    return key;
}

static NSMutableDictionary *XCGraphEnsureCBLocked(id cb) {
    if (!cb) return nil;
    NSString *key = XCPtrKey((__bridge const void *)cb);
    NSMutableDictionary *rec = gActiveCBMap[key];
    if (!rec) {
        int idx = gCBSeq++;
        NSString *cbId = [NSString stringWithFormat:@"cb_%d", idx];
        rec = [NSMutableDictionary dictionaryWithDictionary:@{
            @"id": cbId,
            @"ptr": key,
            @"index": @(idx),
            @"label": XCSafeLabel(cb) ?: @"",
            @"frameIndex": @(atomic_load(&gDoneFrames)),
            @"hasPresent": @NO,
            @"encoders": [NSMutableArray array],
            @"gpuStartTime": @(0.0),
            @"gpuEndTime": @(0.0),
            @"gpuTimeUs": @(0.0),
            @"cpuStartUs": @(XCNowUs()),
            @"cpuEndUs": @(0.0)
        }];
        gActiveCBMap[key] = rec;
        [gGraphCBs addObject:rec];
        if (!gCBDebugStacks[key]) gCBDebugStacks[key] = [NSMutableArray array];
    } else {
        NSString *lbl = XCSafeLabel(cb);
        if (lbl.length > 0) rec[@"label"] = lbl;
    }
    return rec;
}

static void XCGraphAddBindingLocked(NSMutableDictionary *encRec, NSString *listKey, NSString *resId,
                                    NSString *kind, NSString *stage, NSUInteger slot, NSString *access) {
    if (!encRec || resId.length == 0) return;
    NSMutableArray *arr = encRec[listKey];
    for (NSDictionary *item in arr) {
        if ([item[@"resourceId"] isEqualToString:resId] &&
            [item[@"stage"] isEqualToString:stage] &&
            [item[@"slot"] unsignedIntegerValue] == slot) {
            return;
        }
    }
    NSDictionary *res = gGraphResources[resId];
    [arr addObject:@{
        @"resourceId": resId,
        @"label": res[@"label"] ?: @"",
        @"kind": kind ?: @"texture",
        @"stage": stage ?: @"",
        @"slot": @(slot),
        @"access": access ?: @"read"
    }];
}

static NSDictionary *XCGraphSnapshotLocked(NSString *tracePath) {
    NSString *devName = gDevice ? (gDevice.name ?: @"MetalDevice") : @"MetalDevice";
    NSMutableArray *cbsCopy = [NSMutableArray arrayWithCapacity:gGraphCBs.count];
    for (NSDictionary *cb in gGraphCBs) [cbsCopy addObject:[cb copy]];
    NSMutableArray *encsCopy = [NSMutableArray arrayWithCapacity:gGraphEncoders.count];
    for (NSDictionary *e in gGraphEncoders) [encsCopy addObject:[e copy]];
    NSMutableDictionary *resCopy = [NSMutableDictionary dictionaryWithCapacity:gGraphResources.count];
    [gGraphResources enumerateKeysAndObjectsUsingBlock:^(id k, id obj, BOOL *stop) {
        resCopy[k] = [obj copy];
    }];
    return @{
        @"schema": @"xc_frame_graph_raw_v1",
        @"deviceName": devName,
        @"tracePath": tracePath ?: @"",
        @"capturedFrames": @(atomic_load(&gDoneFrames)),
        @"commandBuffers": cbsCopy,
        @"encoders": encsCopy,
        @"resources": resCopy
    };
}

static NSString *XCGraphWriteSidecar(NSString *tracePath) {
    if (!tracePath.length) return @"";
    NSString *graphPath = [tracePath stringByAppendingString:@".xcgraph.json"];
    NSDictionary *snap = nil;
    pthread_mutex_lock(&gGraphLock);
    snap = XCGraphSnapshotLocked(tracePath);
    pthread_mutex_unlock(&gGraphLock);
    if (!snap) return @"";
    NSError *err = nil;
    NSData *json = [NSJSONSerialization dataWithJSONObject:snap options:0 error:&err];
    if (json && [json writeToFile:graphPath atomically:YES]) {
        return graphPath;
    }
    return @"";
}

// ---- Objective-C Hook Registry ----
static NSString *XCMethodKey(Class c, SEL s) {
    return [NSString stringWithFormat:@"%p_%s", (void *)c, sel_getName(s)];
}

static IMP XCFindOrig(Class c, SEL s) {
    IMP found = NULL;
    pthread_mutex_lock(&gHookLock);
    while (c) {
        NSValue *v = gOrigMethods[XCMethodKey(c, s)];
        if (v) { found = (IMP)v.pointerValue; break; }
        c = class_getSuperclass(c);
    }
    pthread_mutex_unlock(&gHookLock);
    return found;
}

static id<MTLDevice> XCDeviceForObject(id obj) {
    if (obj) {
        @try {
            SEL ds = @selector(device);
            if ([obj respondsToSelector:ds]) {
                id d = ((id (*)(id, SEL))objc_msgSend)(obj, ds);
                if (d) return d;
            }
        } @catch (__unused NSException *e) {}
    }
    if (!gDevice) gDevice = MTLCreateSystemDefaultDevice();
    return gDevice;
}

static MTLCaptureManager *XCMgr(void) {
    if (!gDevice) gDevice = MTLCreateSystemDefaultDevice();
    return [MTLCaptureManager sharedCaptureManager];
}

static unsigned long long XCDirBytes(NSString *path, NSUInteger *fileCount, BOOL *hasIndex, BOOL *hasMeta) {
    NSFileManager *fm = [NSFileManager defaultManager];
    BOOL isDir = NO;
    if (![fm fileExistsAtPath:path isDirectory:&isDir]) return 0;
    if (!isDir) {
        if (fileCount) *fileCount = 1;
        return [[fm attributesOfItemAtPath:path error:nil][NSFileSize] unsignedLongLongValue];
    }
    __block unsigned long long total = 0;
    NSUInteger cnt = 0;
    BOOL idx = NO, meta = NO;
    NSDirectoryEnumerator *en = [fm enumeratorAtPath:path];
    NSString *sub;
    while ((sub = [en nextObject])) {
        NSString *full = [path stringByAppendingPathComponent:sub];
        BOOL subDir = NO;
        if ([fm fileExistsAtPath:full isDirectory:&subDir] && !subDir) {
            cnt++;
            NSString *last = sub.lastPathComponent;
            if ([last isEqualToString:@"index"]) idx = YES;
            if ([last hasPrefix:@"metadata"]) meta = YES;
            total += [[fm attributesOfItemAtPath:full error:nil][NSFileSize] unsignedLongLongValue];
        }
    }
    if (fileCount) *fileCount = cnt;
    if (hasIndex) *hasIndex = idx;
    if (hasMeta) *hasMeta = meta;
    return total;
}

static void XCSetResultAndIdle(NSDictionary *res, int gen) {
    dispatch_semaphore_t sem = nil;
    @synchronized (gCapLock) {
        if (gen != atomic_load(&gGen)) return;
        gResult = res;
        atomic_store(&gState, 0);
        sem = gDoneSem;
    }
    if (sem) dispatch_semaphore_signal(sem);
}

static void XCWaitFilesSettledAndFinish(NSString *path, int doneFrames, int gen) {
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSDate *stopAt = [NSDate date];
        unsigned long long lastBytes = 0;
        NSUInteger lastCount = 0;
        int stable = 0;
        for (int i = 0; i < 100; i++) {
            usleep(200000);
            NSUInteger cnt = 0;
            BOOL hasIdx = NO, hasMeta = NO;
            unsigned long long cur = XCDirBytes(path, &cnt, &hasIdx, &hasMeta);
            NSTimeInterval elapsed = -[stopAt timeIntervalSinceNow];
            if (cur > 0 && cnt >= 2 && hasIdx && cur == lastBytes && cnt == lastCount) stable++;
            else stable = 0;
            lastBytes = cur;
            lastCount = cnt;
            if (stable >= 5 && elapsed >= 1.0 && hasMeta) break;
            if (stable >= 10 && elapsed >= 2.0) break;
        }
        // Give completed handlers a brief moment to record GPUStartTime/GPUEndTime
        usleep(120000);
        NSString *graphPath = XCGraphWriteSidecar(path);
        NSUInteger fc = 0;
        unsigned long long bytes = XCDirBytes(path, &fc, NULL, NULL);
        NSArray *items = [[NSFileManager defaultManager] contentsOfDirectoryAtPath:path error:nil];
        BOOL ok = (bytes > 0 && items.count > 0);
        XCSetResultAndIdle(@{
            @"ok": @(ok),
            @"path": path ?: @"",
            @"graphPath": graphPath ?: @"",
            @"bytes": @(bytes),
            @"files": @(fc),
            @"doneFrames": @(doneFrames),
            @"items": items ?: @[],
            @"error": ok ? @"" : @"trace 目录为空或未生成"
        }, gen);
    });
}

static void XCStopCaptureInline(void) {
    int gen = atomic_load(&gGen);
    int df = atomic_load(&gDoneFrames);
    MTLCaptureManager *mgr = XCMgr();
    if (mgr.isCapturing) [mgr stopCapture];
    NSString *path = [gOutPath copy];
    XCWaitFilesSettledAndFinish(path, df, gen);
}

static void XCAfterPresentCommit(id cb) {
    int st = atomic_load_explicit(&gState, memory_order_acquire);
    if (st == 0 || st == 3) return;
    if (atomic_load(&gScopeTime)) return;

    if (st == 1) {
        @try {
            NSFileManager *fm = [NSFileManager defaultManager];
            [fm removeItemAtPath:gOutPath error:nil];
            [fm removeItemAtPath:[gOutPath stringByAppendingString:@".xcgraph.json"] error:nil];
            [fm createDirectoryAtPath:[gOutPath stringByDeletingLastPathComponent] withIntermediateDirectories:YES attributes:nil error:nil];
            pthread_mutex_lock(&gGraphLock);
            XCGraphResetLocked();
            pthread_mutex_unlock(&gGraphLock);
            MTLCaptureManager *mgr = XCMgr();
            MTLCaptureDescriptor *desc = [[MTLCaptureDescriptor alloc] init];
            desc.captureObject = XCDeviceForObject(cb);
            desc.destination = MTLCaptureDestinationGPUTraceDocument;
            desc.outputURL = [NSURL fileURLWithPath:gOutPath];
            NSError *err = nil;
            BOOL ok = [mgr startCaptureWithDescriptor:desc error:&err];
            if (ok) {
                // Rehook synchronously so CaptureMTL* wrappers are hooked before next frame encodes
                XCRehookAfterStart();
                atomic_store(&gDoneFrames, 0);
                atomic_store(&gState, 2);
            } else {
                NSString *msg = err.localizedDescription ?: @"startCapture failed";
                gLastError = msg;
                XCSetResultAndIdle(@{@"ok": @NO, @"error": msg, @"path": gOutPath ?: @""}, atomic_load(&gGen));
            }
        } @catch (NSException *e) {
            gLastError = e.reason ?: @"startCapture exception";
            XCSetResultAndIdle(@{@"ok": @NO, @"error": gLastError, @"path": gOutPath ?: @""}, atomic_load(&gGen));
        }
        return;
    }

    if (st == 2) {
        int df = atomic_fetch_add(&gDoneFrames, 1) + 1;
        if (df >= atomic_load(&gTargetFrames)) {
            BOOL doStop = NO;
            @synchronized (gCapLock) {
                if (atomic_load(&gState) == 2) {
                    atomic_store(&gState, 3);
                    doStop = YES;
                }
            }
            if (doStop) {
                @try {
                    XCStopCaptureInline();
                } @catch (NSException *e) {
                    XCSetResultAndIdle(@{@"ok": @NO, @"error": e.reason ?: @"stopCapture exception", @"path": gOutPath ?: @""}, atomic_load(&gGen));
                }
            }
        }
    }
}

// ---- CommandBuffer Hooks ----
static void XCPushDebugGroupHook(id self, SEL _cmd, NSString *str) {
    typedef void (*Fn)(id, SEL, NSString *);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    int outer = (tInHook == 0);
    if (outer && atomic_load_explicit(&gState, memory_order_acquire) == 2 && str) {
        pthread_mutex_lock(&gGraphLock);
        NSString *key = XCPtrKey((__bridge const void *)self);
        NSMutableArray *stk = gCBDebugStacks[key];
        if (!stk) { stk = [NSMutableArray array]; gCBDebugStacks[key] = stk; }
        [stk addObject:[str copy]];
        pthread_mutex_unlock(&gGraphLock);
    }
    tInHook++;
    if (orig) orig(self, _cmd, str);
    tInHook--;
}

static void XCPopDebugGroupHook(id self, SEL _cmd) {
    typedef void (*Fn)(id, SEL);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    int outer = (tInHook == 0);
    if (outer && atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSString *key = XCPtrKey((__bridge const void *)self);
        NSMutableArray *stk = gCBDebugStacks[key];
        if (stk.count > 0) [stk removeLastObject];
        pthread_mutex_unlock(&gGraphLock);
    }
    tInHook++;
    if (orig) orig(self, _cmd);
    tInHook--;
}

static NSMutableDictionary *XCRecordAttachmentLocked(NSString *slot, MTLRenderPassAttachmentDescriptor *att, BOOL isColor, MTLClearColor cc) {
    if (!att || !att.texture) return nil;
    NSString *resId = XCGraphRegisterTextureLocked(att.texture, NO);
    NSString *resolveId = att.resolveTexture ? XCGraphRegisterTextureLocked(att.resolveTexture, NO) : @"";
    NSDictionary *res = gGraphResources[resId];
    NSMutableDictionary *d = [NSMutableDictionary dictionaryWithDictionary:@{
        @"slot": slot,
        @"resourceId": resId,
        @"label": res[@"label"] ?: @"",
        @"width": res[@"width"] ?: @(0),
        @"height": res[@"height"] ?: @(0),
        @"depth": res[@"depth"] ?: @(1),
        @"pixelFormat": res[@"pixelFormat"] ?: @(0),
        @"sampleCount": res[@"sampleCount"] ?: @(1),
        @"storageMode": res[@"storageMode"] ?: @(0),
        @"mipLevel": @(att.level),
        @"slice": @(att.slice),
        @"loadAction": @((NSUInteger)att.loadAction),
        @"storeAction": @((NSUInteger)att.storeAction),
        @"resolveResourceId": resolveId ?: @""
    }];
    if (isColor) {
        d[@"clearColor"] = @[@(cc.red), @(cc.green), @(cc.blue), @(cc.alpha)];
    }
    return d;
}

static id XCRenderEncoderWithDescHook(id self, SEL _cmd, MTLRenderPassDescriptor *desc) {
    typedef id (*Fn)(id, SEL, MTLRenderPassDescriptor *);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    int outer = (tInHook == 0);
    tInHook++;
    id enc = orig ? orig(self, _cmd, desc) : nil;
    tInHook--;
    if (outer && enc && atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        // Ensure concrete encoder class (including CaptureMTLRenderCommandEncoder) is hooked
        Class encCls = object_getClass(enc);
        static Class lastRenderCls = Nil;
        if (encCls != lastRenderCls) {
            lastRenderCls = encCls;
            XCRehookAfterStart();
        }
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *cbRec = XCGraphEnsureCBLocked(self);
        NSString *cbKey = XCPtrKey((__bridge const void *)self);
        NSArray *dg = [gCBDebugStacks[cbKey] copy] ?: @[];
        int idx = gEncSeq++;
        NSString *encId = [NSString stringWithFormat:@"enc_%d", idx];
        NSMutableArray *attachments = [NSMutableArray array];
        if (desc) {
            for (NSUInteger i = 0; i < 8; i++) {
                MTLRenderPassColorAttachmentDescriptor *ca = desc.colorAttachments[i];
                if (ca && ca.texture) {
                    NSMutableDictionary *ad = XCRecordAttachmentLocked(
                        [NSString stringWithFormat:@"color%lu", (unsigned long)i],
                        ca, YES, ca.clearColor);
                    if (ad) [attachments addObject:ad];
                }
            }
            if (desc.depthAttachment && desc.depthAttachment.texture) {
                NSMutableDictionary *ad = XCRecordAttachmentLocked(@"depth", desc.depthAttachment, NO, MTLClearColorMake(0,0,0,0));
                if (ad) [attachments addObject:ad];
            }
            if (desc.stencilAttachment && desc.stencilAttachment.texture) {
                NSMutableDictionary *ad = XCRecordAttachmentLocked(@"stencil", desc.stencilAttachment, NO, MTLClearColorMake(0,0,0,0));
                if (ad) [attachments addObject:ad];
            }
        }
        NSMutableDictionary *encRec = [NSMutableDictionary dictionaryWithDictionary:@{
            @"id": encId,
            @"index": @(idx),
            @"commandBufferId": cbRec[@"id"],
            @"type": @"render",
            @"label": XCSafeLabel(enc) ?: @"",
            @"debugGroups": dg,
            @"drawCount": @(0),
            @"dispatchCount": @(0),
            @"blitCount": @(0),
            @"blitBytes": @(0),
            @"cpuStartUs": @(XCNowUs()),
            @"cpuEndUs": @(0.0),
            @"attachments": attachments,
            @"reads": [NSMutableArray array],
            @"writes": [NSMutableArray array],
            @"syncIn": [NSMutableArray array],
            @"syncOut": [NSMutableArray array]
        }];
        gActiveEncMap[XCPtrKey((__bridge const void *)enc)] = encRec;
        [gGraphEncoders addObject:encRec];
        [(NSMutableArray *)cbRec[@"encoders"] addObject:encId];
        pthread_mutex_unlock(&gGraphLock);
    }
    return enc;
}

static void XCRecordNonRenderEncoder(id cb, id enc, NSString *type) {
    if (!enc || atomic_load_explicit(&gState, memory_order_acquire) != 2) return;
    XCRehookAfterStart();
    pthread_mutex_lock(&gGraphLock);
    NSMutableDictionary *cbRec = XCGraphEnsureCBLocked(cb);
    NSString *cbKey = XCPtrKey((__bridge const void *)cb);
    NSArray *dg = [gCBDebugStacks[cbKey] copy] ?: @[];
    int idx = gEncSeq++;
    NSString *encId = [NSString stringWithFormat:@"enc_%d", idx];
    NSMutableDictionary *encRec = [NSMutableDictionary dictionaryWithDictionary:@{
        @"id": encId,
        @"index": @(idx),
        @"commandBufferId": cbRec[@"id"],
        @"type": type,
        @"label": XCSafeLabel(enc) ?: @"",
        @"debugGroups": dg,
        @"drawCount": @(0),
        @"dispatchCount": @(0),
        @"blitCount": @(0),
        @"blitBytes": @(0),
        @"cpuStartUs": @(XCNowUs()),
        @"cpuEndUs": @(0.0),
        @"attachments": [NSMutableArray array],
        @"reads": [NSMutableArray array],
        @"writes": [NSMutableArray array],
        @"syncIn": [NSMutableArray array],
        @"syncOut": [NSMutableArray array]
    }];
    gActiveEncMap[XCPtrKey((__bridge const void *)enc)] = encRec;
    [gGraphEncoders addObject:encRec];
    [(NSMutableArray *)cbRec[@"encoders"] addObject:encId];
    pthread_mutex_unlock(&gGraphLock);
}

static id XCComputeEncoderHook0(id self, SEL _cmd) {
    typedef id (*Fn)(id, SEL);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    int outer = (tInHook == 0);
    tInHook++;
    id enc = orig ? orig(self, _cmd) : nil;
    tInHook--;
    if (outer) XCRecordNonRenderEncoder(self, enc, @"compute");
    return enc;
}

static id XCComputeEncoderHook1(id self, SEL _cmd, id arg) {
    typedef id (*Fn)(id, SEL, id);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    int outer = (tInHook == 0);
    tInHook++;
    id enc = orig ? orig(self, _cmd, arg) : nil;
    tInHook--;
    if (outer) XCRecordNonRenderEncoder(self, enc, @"compute");
    return enc;
}

static id XCComputeEncoderHookDispatch(id self, SEL _cmd, MTLDispatchType dt) {
    typedef id (*Fn)(id, SEL, MTLDispatchType);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    int outer = (tInHook == 0);
    tInHook++;
    id enc = orig ? orig(self, _cmd, dt) : nil;
    tInHook--;
    if (outer) XCRecordNonRenderEncoder(self, enc, @"compute");
    return enc;
}

static id XCBlitEncoderHook0(id self, SEL _cmd) {
    typedef id (*Fn)(id, SEL);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    int outer = (tInHook == 0);
    tInHook++;
    id enc = orig ? orig(self, _cmd) : nil;
    tInHook--;
    if (outer) XCRecordNonRenderEncoder(self, enc, @"blit");
    return enc;
}

static id XCBlitEncoderHook1(id self, SEL _cmd, id arg) {
    typedef id (*Fn)(id, SEL, id);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    int outer = (tInHook == 0);
    tInHook++;
    id enc = orig ? orig(self, _cmd, arg) : nil;
    tInHook--;
    if (outer) XCRecordNonRenderEncoder(self, enc, @"blit");
    return enc;
}

// ---- Render / Compute / Blit Encoder Hooks ----
static void XCEndEncodingHook(id self, SEL _cmd) {
    typedef void (*Fn)(id, SEL);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSString *key = XCPtrKey((__bridge const void *)self);
        NSMutableDictionary *encRec = gActiveEncMap[key];
        if (encRec) {
            NSString *lbl = XCSafeLabel(self);
            if (lbl.length > 0) encRec[@"label"] = lbl;
            encRec[@"cpuEndUs"] = @(XCNowUs());
            [gActiveEncMap removeObjectForKey:key];
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd);
}

static void XCSetFragTexHook(id self, SEL _cmd, id<MTLTexture> tex, NSUInteger idx) {
    typedef void (*Fn)(id, SEL, id<MTLTexture>, NSUInteger);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (tex && atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            NSString *rid = XCGraphRegisterTextureLocked(tex, NO);
            XCGraphAddBindingLocked(encRec, @"reads", rid, @"texture", @"fragment", idx, @"read");
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, tex, idx);
}

static void XCSetVertTexHook(id self, SEL _cmd, id<MTLTexture> tex, NSUInteger idx) {
    typedef void (*Fn)(id, SEL, id<MTLTexture>, NSUInteger);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (tex && atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            NSString *rid = XCGraphRegisterTextureLocked(tex, NO);
            XCGraphAddBindingLocked(encRec, @"reads", rid, @"texture", @"vertex", idx, @"read");
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, tex, idx);
}

static void XCSetFragTexturesHook(id self, SEL _cmd, const id<MTLTexture> *textures, NSRange range) {
    typedef void (*Fn)(id, SEL, const id<MTLTexture> *, NSRange);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (textures && range.length > 0 && atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            for (NSUInteger i = 0; i < range.length; i++) {
                id<MTLTexture> tex = textures[i];
                if (!tex) continue;
                NSString *rid = XCGraphRegisterTextureLocked(tex, NO);
                XCGraphAddBindingLocked(encRec, @"reads", rid, @"texture", @"fragment", range.location + i, @"read");
            }
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, textures, range);
}

static void XCSetVertTexturesHook(id self, SEL _cmd, const id<MTLTexture> *textures, NSRange range) {
    typedef void (*Fn)(id, SEL, const id<MTLTexture> *, NSRange);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (textures && range.length > 0 && atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            for (NSUInteger i = 0; i < range.length; i++) {
                id<MTLTexture> tex = textures[i];
                if (!tex) continue;
                NSString *rid = XCGraphRegisterTextureLocked(tex, NO);
                XCGraphAddBindingLocked(encRec, @"reads", rid, @"texture", @"vertex", range.location + i, @"read");
            }
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, textures, range);
}

static void XCSetComputeTexHook(id self, SEL _cmd, id<MTLTexture> tex, NSUInteger idx) {
    typedef void (*Fn)(id, SEL, id<MTLTexture>, NSUInteger);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (tex && atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            NSString *rid = XCGraphRegisterTextureLocked(tex, NO);
            MTLTextureUsage u = 0;
            @try { u = tex.usage; } @catch (__unused NSException *e) {}
            if (u & MTLTextureUsageShaderWrite) {
                XCGraphAddBindingLocked(encRec, @"writes", rid, @"texture", @"compute", idx, @"write");
            } else {
                XCGraphAddBindingLocked(encRec, @"reads", rid, @"texture", @"compute", idx, @"read");
            }
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, tex, idx);
}

static void XCSetComputeTexturesHook(id self, SEL _cmd, const id<MTLTexture> *textures, NSRange range) {
    typedef void (*Fn)(id, SEL, const id<MTLTexture> *, NSRange);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (textures && range.length > 0 && atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            for (NSUInteger i = 0; i < range.length; i++) {
                id<MTLTexture> tex = textures[i];
                if (!tex) continue;
                NSString *rid = XCGraphRegisterTextureLocked(tex, NO);
                MTLTextureUsage u = 0;
                @try { u = tex.usage; } @catch (__unused NSException *e) {}
                if (u & MTLTextureUsageShaderWrite) {
                    XCGraphAddBindingLocked(encRec, @"writes", rid, @"texture", @"compute", range.location + i, @"write");
                } else {
                    XCGraphAddBindingLocked(encRec, @"reads", rid, @"texture", @"compute", range.location + i, @"read");
                }
            }
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, textures, range);
}

static void XCSetFragBufHook(id self, SEL _cmd, id<MTLBuffer> buf, NSUInteger offset, NSUInteger idx) {
    typedef void (*Fn)(id, SEL, id<MTLBuffer>, NSUInteger, NSUInteger);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (buf && atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            NSString *rid = XCGraphRegisterBufferLocked(buf);
            XCGraphAddBindingLocked(encRec, @"reads", rid, @"buffer", @"fragment", idx, @"read");
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, buf, offset, idx);
}

static void XCSetVertBufHook(id self, SEL _cmd, id<MTLBuffer> buf, NSUInteger offset, NSUInteger idx) {
    typedef void (*Fn)(id, SEL, id<MTLBuffer>, NSUInteger, NSUInteger);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (buf && atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            NSString *rid = XCGraphRegisterBufferLocked(buf);
            XCGraphAddBindingLocked(encRec, @"reads", rid, @"buffer", @"vertex", idx, @"read");
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, buf, offset, idx);
}

static void XCIncDraw(id self) {
    if (atomic_load_explicit(&gState, memory_order_acquire) != 2) return;
    pthread_mutex_lock(&gGraphLock);
    NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
    if (encRec) encRec[@"drawCount"] = @([encRec[@"drawCount"] intValue] + 1);
    pthread_mutex_unlock(&gGraphLock);
}

static void XCIncDispatch(id self) {
    if (atomic_load_explicit(&gState, memory_order_acquire) != 2) return;
    pthread_mutex_lock(&gGraphLock);
    NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
    if (encRec) encRec[@"dispatchCount"] = @([encRec[@"dispatchCount"] intValue] + 1);
    pthread_mutex_unlock(&gGraphLock);
}

static void XCDrawPrim3Hook(id self, SEL _cmd, MTLPrimitiveType pt, NSUInteger vs, NSUInteger vc) {
    typedef void (*Fn)(id, SEL, MTLPrimitiveType, NSUInteger, NSUInteger);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    XCIncDraw(self);
    if (orig) orig(self, _cmd, pt, vs, vc);
}

static void XCDrawPrim4Hook(id self, SEL _cmd, MTLPrimitiveType pt, NSUInteger vs, NSUInteger vc, NSUInteger ic) {
    typedef void (*Fn)(id, SEL, MTLPrimitiveType, NSUInteger, NSUInteger, NSUInteger);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    XCIncDraw(self);
    if (orig) orig(self, _cmd, pt, vs, vc, ic);
}

static void XCDrawPrim5Hook(id self, SEL _cmd, MTLPrimitiveType pt, NSUInteger vs, NSUInteger vc, NSUInteger ic, NSUInteger bi) {
    typedef void (*Fn)(id, SEL, MTLPrimitiveType, NSUInteger, NSUInteger, NSUInteger, NSUInteger);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    XCIncDraw(self);
    if (orig) orig(self, _cmd, pt, vs, vc, ic, bi);
}

static void XCDrawIdx4Hook(id self, SEL _cmd, MTLPrimitiveType pt, NSUInteger ic, MTLIndexType it, id<MTLBuffer> ib, NSUInteger ibo) {
    typedef void (*Fn)(id, SEL, MTLPrimitiveType, NSUInteger, MTLIndexType, id<MTLBuffer>, NSUInteger);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    XCIncDraw(self);
    if (orig) orig(self, _cmd, pt, ic, it, ib, ibo);
}

static void XCDrawIdx6Hook(id self, SEL _cmd, MTLPrimitiveType pt, NSUInteger ic, MTLIndexType it, id<MTLBuffer> ib, NSUInteger ibo, NSUInteger inst) {
    typedef void (*Fn)(id, SEL, MTLPrimitiveType, NSUInteger, MTLIndexType, id<MTLBuffer>, NSUInteger, NSUInteger);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    XCIncDraw(self);
    if (orig) orig(self, _cmd, pt, ic, it, ib, ibo, inst);
}

static void XCDrawIdx8Hook(id self, SEL _cmd, MTLPrimitiveType pt, NSUInteger ic, MTLIndexType it, id<MTLBuffer> ib, NSUInteger ibo, NSUInteger inst, NSInteger bv, NSUInteger bi) {
    typedef void (*Fn)(id, SEL, MTLPrimitiveType, NSUInteger, MTLIndexType, id<MTLBuffer>, NSUInteger, NSUInteger, NSInteger, NSUInteger);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    XCIncDraw(self);
    if (orig) orig(self, _cmd, pt, ic, it, ib, ibo, inst, bv, bi);
}

static void XCDispatchTGHook(id self, SEL _cmd, MTLSize tg, MTLSize tptg) {
    typedef void (*Fn)(id, SEL, MTLSize, MTLSize);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    XCIncDispatch(self);
    if (orig) orig(self, _cmd, tg, tptg);
}

static void XCDispatchThreadsHook(id self, SEL _cmd, MTLSize threads, MTLSize tptg) {
    typedef void (*Fn)(id, SEL, MTLSize, MTLSize);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    XCIncDispatch(self);
    if (orig) orig(self, _cmd, threads, tptg);
}

// ---- Fence Sync Hooks ----
static void XCRenderSetColorStoreActionHook(id self, SEL _cmd, MTLStoreAction action, NSUInteger idx) {
    typedef void (*Fn)(id, SEL, MTLStoreAction, NSUInteger);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            NSString *slot = [NSString stringWithFormat:@"color%lu", (unsigned long)idx];
            for (NSMutableDictionary *a in encRec[@"attachments"]) {
                if ([a[@"slot"] isEqualToString:slot]) a[@"storeAction"] = @((NSUInteger)action);
            }
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, action, idx);
}

static void XCRenderSetDepthStoreActionHook(id self, SEL _cmd, MTLStoreAction action) {
    typedef void (*Fn)(id, SEL, MTLStoreAction);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            for (NSMutableDictionary *a in encRec[@"attachments"]) {
                if ([a[@"slot"] isEqualToString:@"depth"]) a[@"storeAction"] = @((NSUInteger)action);
            }
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, action);
}

static void XCRenderSetStencilStoreActionHook(id self, SEL _cmd, MTLStoreAction action) {
    typedef void (*Fn)(id, SEL, MTLStoreAction);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            for (NSMutableDictionary *a in encRec[@"attachments"]) {
                if ([a[@"slot"] isEqualToString:@"stencil"]) a[@"storeAction"] = @((NSUInteger)action);
            }
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, action);
}

static void XCRenderUpdateFenceHook(id self, SEL _cmd, id<MTLFence> fence, MTLRenderStages stages) {
    typedef void (*Fn)(id, SEL, id<MTLFence>, MTLRenderStages);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (fence && atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            NSString *fid = XCGraphRegisterFenceLocked(fence);
            [(NSMutableArray *)encRec[@"syncOut"] addObject:@{
                @"kind": @"fence", @"id": fid, @"label": XCSafeLabel(fence) ?: @"", @"stages": @((NSUInteger)stages)
            }];
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, fence, stages);
}

static void XCRenderWaitFenceHook(id self, SEL _cmd, id<MTLFence> fence, MTLRenderStages stages) {
    typedef void (*Fn)(id, SEL, id<MTLFence>, MTLRenderStages);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (fence && atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            NSString *fid = XCGraphRegisterFenceLocked(fence);
            [(NSMutableArray *)encRec[@"syncIn"] addObject:@{
                @"kind": @"fence", @"id": fid, @"label": XCSafeLabel(fence) ?: @"", @"stages": @((NSUInteger)stages)
            }];
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, fence, stages);
}

static void XCSimpleUpdateFenceHook(id self, SEL _cmd, id<MTLFence> fence) {
    typedef void (*Fn)(id, SEL, id<MTLFence>);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (fence && atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            NSString *fid = XCGraphRegisterFenceLocked(fence);
            [(NSMutableArray *)encRec[@"syncOut"] addObject:@{
                @"kind": @"fence", @"id": fid, @"label": XCSafeLabel(fence) ?: @"", @"stages": @(0)
            }];
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, fence);
}

static void XCSimpleWaitFenceHook(id self, SEL _cmd, id<MTLFence> fence) {
    typedef void (*Fn)(id, SEL, id<MTLFence>);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (fence && atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            NSString *fid = XCGraphRegisterFenceLocked(fence);
            [(NSMutableArray *)encRec[@"syncIn"] addObject:@{
                @"kind": @"fence", @"id": fid, @"label": XCSafeLabel(fence) ?: @"", @"stages": @(0)
            }];
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, fence);
}

// ---- Blit Hooks ----
static void XCBlitCopyTexFullHook(id self, SEL _cmd,
                                  id<MTLTexture> src, NSUInteger ss, NSUInteger sl, MTLOrigin so, MTLSize sz,
                                  id<MTLTexture> dst, NSUInteger ds, NSUInteger dl, MTLOrigin dorg) {
    typedef void (*Fn)(id, SEL, id<MTLTexture>, NSUInteger, NSUInteger, MTLOrigin, MTLSize, id<MTLTexture>, NSUInteger, NSUInteger, MTLOrigin);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            encRec[@"blitCount"] = @([encRec[@"blitCount"] intValue] + 1);
            if (src) {
                NSString *sid = XCGraphRegisterTextureLocked(src, NO);
                XCGraphAddBindingLocked(encRec, @"reads", sid, @"texture", @"blit", 0, @"read");
            }
            if (dst) {
                NSString *did = XCGraphRegisterTextureLocked(dst, NO);
                XCGraphAddBindingLocked(encRec, @"writes", did, @"texture", @"blit", 0, @"write");
            }
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, src, ss, sl, so, sz, dst, ds, dl, dorg);
}

static void XCBlitCopyTexSimpleHook(id self, SEL _cmd, id<MTLTexture> src, id<MTLTexture> dst) {
    typedef void (*Fn)(id, SEL, id<MTLTexture>, id<MTLTexture>);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            encRec[@"blitCount"] = @([encRec[@"blitCount"] intValue] + 1);
            if (src) XCGraphAddBindingLocked(encRec, @"reads", XCGraphRegisterTextureLocked(src, NO), @"texture", @"blit", 0, @"read");
            if (dst) XCGraphAddBindingLocked(encRec, @"writes", XCGraphRegisterTextureLocked(dst, NO), @"texture", @"blit", 0, @"write");
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, src, dst);
}

static void XCBlitCopyBufHook(id self, SEL _cmd, id<MTLBuffer> src, NSUInteger so, id<MTLBuffer> dst, NSUInteger dorg, NSUInteger sz) {
    typedef void (*Fn)(id, SEL, id<MTLBuffer>, NSUInteger, id<MTLBuffer>, NSUInteger, NSUInteger);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            encRec[@"blitCount"] = @([encRec[@"blitCount"] intValue] + 1);
            encRec[@"blitBytes"] = @([encRec[@"blitBytes"] unsignedLongLongValue] + (unsigned long long)sz);
            if (src) XCGraphAddBindingLocked(encRec, @"reads", XCGraphRegisterBufferLocked(src), @"buffer", @"blit", 0, @"read");
            if (dst) XCGraphAddBindingLocked(encRec, @"writes", XCGraphRegisterBufferLocked(dst), @"buffer", @"blit", 0, @"write");
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, src, so, dst, dorg, sz);
}

static void XCBlitGenMipsHook(id self, SEL _cmd, id<MTLTexture> tex) {
    typedef void (*Fn)(id, SEL, id<MTLTexture>);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    if (tex && atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        pthread_mutex_lock(&gGraphLock);
        NSMutableDictionary *encRec = gActiveEncMap[XCPtrKey((__bridge const void *)self)];
        if (encRec) {
            encRec[@"blitCount"] = @([encRec[@"blitCount"] intValue] + 1);
            NSString *tid = XCGraphRegisterTextureLocked(tex, NO);
            XCGraphAddBindingLocked(encRec, @"reads", tid, @"texture", @"blit", 0, @"read");
            XCGraphAddBindingLocked(encRec, @"writes", tid, @"texture", @"blit", 0, @"write");
        }
        pthread_mutex_unlock(&gGraphLock);
    }
    if (orig) orig(self, _cmd, tex);
}

static void XCCommitHook(id self, SEL _cmd) {
    typedef void (*Fn)(id, SEL);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    int outer = (tInCommit == 0);
    int pend = tPendPresent;
    tPendPresent = 0;
    if (outer) {
        NSString *cbKey = XCPtrKey((__bridge const void *)self);
        pthread_mutex_lock(&gGraphLock);
        if (gPresentedCBs && [gPresentedCBs containsObject:cbKey]) {
            pend = 1;
            [gPresentedCBs removeObject:cbKey];
        }
        pthread_mutex_unlock(&gGraphLock);
    }

    if (outer && atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        NSMutableDictionary *cbRec = nil;
        pthread_mutex_lock(&gGraphLock);
        cbRec = XCGraphEnsureCBLocked(self);
        if (cbRec) {
            NSString *lbl = XCSafeLabel(self);
            if (lbl.length > 0) cbRec[@"label"] = lbl;
            cbRec[@"cpuEndUs"] = @(XCNowUs());
            if (pend) cbRec[@"hasPresent"] = @YES;
        }
        pthread_mutex_unlock(&gGraphLock);
        if (cbRec && [self respondsToSelector:@selector(addCompletedHandler:)]) {
            @try {
                [(id<MTLCommandBuffer>)self addCompletedHandler:^(id<MTLCommandBuffer> completedCB) {
                    CFTimeInterval gs = 0, ge = 0;
                    @try {
                        gs = completedCB.GPUStartTime;
                        ge = completedCB.GPUEndTime;
                    } @catch (__unused NSException *e) {}
                    if (ge > gs && gs > 0) {
                        pthread_mutex_lock(&gGraphLock);
                        cbRec[@"gpuStartTime"] = @(gs);
                        cbRec[@"gpuEndTime"] = @(ge);
                        cbRec[@"gpuTimeUs"] = @((ge - gs) * 1e6);
                        pthread_mutex_unlock(&gGraphLock);
                    }
                }];
            } @catch (__unused NSException *e) {}
        }
    }

    tInCommit++;
    if (orig) orig(self, _cmd);
    tInCommit--;
    atomic_fetch_add(&gTotalCommits, 1);
    if (pend) atomic_fetch_add(&gPresentCommits, 1);
    // Only trigger frame-boundary start/stop on true presentDrawable commits (critical for multi-CB engines like UE5/Unity)
    if (outer && (pend || atomic_load(&gPresentCommits) == 0)) {
        XCAfterPresentCommit(self);
    }
}

static void XCMarkDrawablePresent(id cb, id drawable) {
    pthread_mutex_lock(&gGraphLock);
    if (cb) {
        if (!gPresentedCBs) gPresentedCBs = [NSMutableSet set];
        [gPresentedCBs addObject:XCPtrKey((__bridge const void *)cb)];
    }
    if (atomic_load_explicit(&gState, memory_order_acquire) == 2) {
        NSMutableDictionary *cbRec = XCGraphEnsureCBLocked(cb);
        if (cbRec) cbRec[@"hasPresent"] = @YES;
        if (drawable && [drawable respondsToSelector:@selector(texture)]) {
            @try {
                id<MTLTexture> tex = ((id<MTLTexture> (*)(id, SEL))objc_msgSend)(drawable, @selector(texture));
                if (tex) XCGraphRegisterTextureLocked(tex, YES);
            } @catch (__unused NSException *e) {}
        }
    }
    pthread_mutex_unlock(&gGraphLock);
}

static void XCPresentDrawable1(id self, SEL _cmd, id drawable) {
    typedef void (*Fn)(id, SEL, id);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    tPendPresent = 1;
    XCMarkDrawablePresent(self, drawable);
    if (orig) orig(self, _cmd, drawable);
}

static void XCPresentDrawable2(id self, SEL _cmd, id drawable, uint64_t atTime) {
    typedef void (*Fn)(id, SEL, id, uint64_t);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    tPendPresent = 1;
    XCMarkDrawablePresent(self, drawable);
    if (orig) orig(self, _cmd, drawable, atTime);
}

static void XCPresentDrawable3(id self, SEL _cmd, id drawable, double after) {
    typedef void (*Fn)(id, SEL, id, double);
    Fn orig = (Fn)XCFindOrig(object_getClass(self), _cmd);
    tPendPresent = 1;
    XCMarkDrawablePresent(self, drawable);
    if (orig) orig(self, _cmd, drawable, after);
}

static void XCHookOwnedSelector(Class cls, SEL sel, IMP hookImp) {
    unsigned int n = 0;
    Method *list = class_copyMethodList(cls, &n);
    for (unsigned int i = 0; i < n; i++) {
        if (method_getName(list[i]) != sel) continue;
        IMP cur = method_getImplementation(list[i]);
        if (cur == hookImp) continue;
        NSString *k = XCMethodKey(cls, sel);
        pthread_mutex_lock(&gHookLock);
        if (!gOrigMethods[k]) {
            gOrigMethods[k] = [NSValue valueWithPointer:(const void *)cur];
            method_setImplementation(list[i], hookImp);
            atomic_fetch_add(&gHookedMethods, 1);
        }
        pthread_mutex_unlock(&gHookLock);
    }
    if (list) free(list);
}

static void XCHookClassCB(Class cls) {
    XCHookOwnedSelector(cls, @selector(commit), (IMP)XCCommitHook);
    XCHookOwnedSelector(cls, @selector(presentDrawable:), (IMP)XCPresentDrawable1);
    XCHookOwnedSelector(cls, @selector(presentDrawable:atTime:), (IMP)XCPresentDrawable2);
    XCHookOwnedSelector(cls, @selector(presentDrawable:afterMinimumDuration:), (IMP)XCPresentDrawable3);
    XCHookOwnedSelector(cls, @selector(pushDebugGroup:), (IMP)XCPushDebugGroupHook);
    XCHookOwnedSelector(cls, @selector(popDebugGroup), (IMP)XCPopDebugGroupHook);
    XCHookOwnedSelector(cls, @selector(renderCommandEncoderWithDescriptor:), (IMP)XCRenderEncoderWithDescHook);
    XCHookOwnedSelector(cls, @selector(computeCommandEncoder), (IMP)XCComputeEncoderHook0);
    XCHookOwnedSelector(cls, @selector(computeCommandEncoderWithDescriptor:), (IMP)XCComputeEncoderHook1);
    XCHookOwnedSelector(cls, @selector(computeCommandEncoderWithDispatchType:), (IMP)XCComputeEncoderHookDispatch);
    XCHookOwnedSelector(cls, @selector(blitCommandEncoder), (IMP)XCBlitEncoderHook0);
    XCHookOwnedSelector(cls, @selector(blitCommandEncoderWithDescriptor:), (IMP)XCBlitEncoderHook1);
}

static void XCHookClassRenderEnc(Class cls) {
    XCHookOwnedSelector(cls, @selector(endEncoding), (IMP)XCEndEncodingHook);
    XCHookOwnedSelector(cls, @selector(setFragmentTexture:atIndex:), (IMP)XCSetFragTexHook);
    XCHookOwnedSelector(cls, @selector(setVertexTexture:atIndex:), (IMP)XCSetVertTexHook);
    XCHookOwnedSelector(cls, @selector(setFragmentTextures:withRange:), (IMP)XCSetFragTexturesHook);
    XCHookOwnedSelector(cls, @selector(setVertexTextures:withRange:), (IMP)XCSetVertTexturesHook);
    XCHookOwnedSelector(cls, @selector(setFragmentBuffer:offset:atIndex:), (IMP)XCSetFragBufHook);
    XCHookOwnedSelector(cls, @selector(setVertexBuffer:offset:atIndex:), (IMP)XCSetVertBufHook);
    XCHookOwnedSelector(cls, @selector(drawPrimitives:vertexStart:vertexCount:), (IMP)XCDrawPrim3Hook);
    XCHookOwnedSelector(cls, @selector(drawPrimitives:vertexStart:vertexCount:instanceCount:), (IMP)XCDrawPrim4Hook);
    XCHookOwnedSelector(cls, @selector(drawPrimitives:vertexStart:vertexCount:instanceCount:baseInstance:), (IMP)XCDrawPrim5Hook);
    XCHookOwnedSelector(cls, @selector(drawIndexedPrimitives:indexCount:indexType:indexBuffer:indexBufferOffset:), (IMP)XCDrawIdx4Hook);
    XCHookOwnedSelector(cls, @selector(drawIndexedPrimitives:indexCount:indexType:indexBuffer:indexBufferOffset:instanceCount:), (IMP)XCDrawIdx6Hook);
    XCHookOwnedSelector(cls, @selector(drawIndexedPrimitives:indexCount:indexType:indexBuffer:indexBufferOffset:instanceCount:baseVertex:baseInstance:), (IMP)XCDrawIdx8Hook);
    XCHookOwnedSelector(cls, @selector(updateFence:afterStages:), (IMP)XCRenderUpdateFenceHook);
    XCHookOwnedSelector(cls, @selector(waitForFence:beforeStages:), (IMP)XCRenderWaitFenceHook);
    XCHookOwnedSelector(cls, @selector(setColorStoreAction:atIndex:), (IMP)XCRenderSetColorStoreActionHook);
    XCHookOwnedSelector(cls, @selector(setDepthStoreAction:), (IMP)XCRenderSetDepthStoreActionHook);
    XCHookOwnedSelector(cls, @selector(setStencilStoreAction:), (IMP)XCRenderSetStencilStoreActionHook);
}

static void XCHookClassComputeEnc(Class cls) {
    XCHookOwnedSelector(cls, @selector(endEncoding), (IMP)XCEndEncodingHook);
    XCHookOwnedSelector(cls, @selector(setTexture:atIndex:), (IMP)XCSetComputeTexHook);
    XCHookOwnedSelector(cls, @selector(setTextures:withRange:), (IMP)XCSetComputeTexturesHook);
    XCHookOwnedSelector(cls, @selector(dispatchThreadgroups:threadsPerThreadgroup:), (IMP)XCDispatchTGHook);
    XCHookOwnedSelector(cls, @selector(dispatchThreads:threadsPerThreadgroup:), (IMP)XCDispatchThreadsHook);
    XCHookOwnedSelector(cls, @selector(updateFence:), (IMP)XCSimpleUpdateFenceHook);
    XCHookOwnedSelector(cls, @selector(waitForFence:), (IMP)XCSimpleWaitFenceHook);
}

static void XCHookClassBlitEnc(Class cls) {
    XCHookOwnedSelector(cls, @selector(endEncoding), (IMP)XCEndEncodingHook);
    XCHookOwnedSelector(cls, @selector(copyFromTexture:sourceSlice:sourceLevel:sourceOrigin:sourceSize:toTexture:destinationSlice:destinationLevel:destinationOrigin:), (IMP)XCBlitCopyTexFullHook);
    XCHookOwnedSelector(cls, @selector(copyFromTexture:toTexture:), (IMP)XCBlitCopyTexSimpleHook);
    XCHookOwnedSelector(cls, @selector(copyFromBuffer:sourceOffset:toBuffer:destinationOffset:size:), (IMP)XCBlitCopyBufHook);
    XCHookOwnedSelector(cls, @selector(generateMipmapsForTexture:), (IMP)XCBlitGenMipsHook);
    XCHookOwnedSelector(cls, @selector(updateFence:), (IMP)XCSimpleUpdateFenceHook);
    XCHookOwnedSelector(cls, @selector(waitForFence:), (IMP)XCSimpleWaitFenceHook);
}

static void XCRehookAfterStart(void) {
    int n = objc_getClassList(NULL, 0);
    if (n <= 0) return;
    Class *buf = (Class *)malloc(sizeof(Class) * (size_t)n);
    int got = objc_getClassList(buf, n);
    Protocol *cbProto = @protocol(MTLCommandBuffer);
    Protocol *reProto = @protocol(MTLRenderCommandEncoder);
    Protocol *ceProto = @protocol(MTLComputeCommandEncoder);
    Protocol *beProto = @protocol(MTLBlitCommandEncoder);
    for (int i = 0; i < got; i++) {
        Class cls = buf[i];
        if (class_conformsToProtocol(cls, cbProto)) XCHookClassCB(cls);
        if (class_conformsToProtocol(cls, reProto)) XCHookClassRenderEnc(cls);
        if (class_conformsToProtocol(cls, ceProto)) XCHookClassComputeEnc(cls);
        if (class_conformsToProtocol(cls, beProto)) XCHookClassBlitEnc(cls);
    }
    free(buf);
}

static void XCEnsureHooks(void) {
    XCRehookAfterStart();
}

static BOOL XCMainThreadResponsive(double timeoutSec) {
    if (pthread_main_np()) return YES;
    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    dispatch_async(dispatch_get_main_queue(), ^{
        dispatch_semaphore_signal(sem);
    });
    long r = dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(timeoutSec * NSEC_PER_SEC)));
    return r == 0;
}

static NSDictionary *XCStatus(void) {
    if (!gSupports) {
        @try {
            gSupports = @([XCMgr() supportsDestination:MTLCaptureDestinationGPUTraceDocument]);
        } @catch (__unused NSException *e) {
            gSupports = @NO;
        }
    }
    int st = atomic_load(&gState);
    return @{
        @"ok": @YES,
        @"pid": @(getpid()),
        @"supports": gSupports ?: @NO,
        @"isCapturing": @([XCMgr() isCapturing]),
        @"capturing": @(st != 0),
        @"state": @(st),
        @"doneFrames": @(atomic_load(&gDoneFrames)),
        @"targetFrames": @(atomic_load(&gTargetFrames)),
        @"totalCommits": @(atomic_load(&gTotalCommits)),
        @"presentCommits": @(atomic_load(&gPresentCommits)),
        @"hookedMethods": @(atomic_load(&gHookedMethods)),
        @"mainResponsive": @(XCMainThreadResponsive(0.35)),
        @"lastError": gLastError ?: @""
    };
}

static NSDictionary *XCDoCapture(NSDictionary *req) {
    if (![gCapLock tryLock]) {
        return @{@"ok": @NO, @"busy": @YES, @"error": @"已有抓帧任务正在进行"};
    }
    @try {
        NSString *scope = [req[@"scope"] isKindOfClass:[NSString class]] ? req[@"scope"] : @"frame";
        BOOL isTime = [scope isEqualToString:@"time"];
        int count = req[@"count"] ? [req[@"count"] intValue] : 1;
        if (count < 1) count = 1;
        if (count > 64) count = 64;
        double seconds = req[@"seconds"] ? [req[@"seconds"] doubleValue] : 1.0;
        if (seconds < 0.2) seconds = 0.2;
        if (seconds > 30.0) seconds = 30.0;

        NSString *path = [req[@"path"] isKindOfClass:[NSString class]] ? [req[@"path"] copy] : @"";
        if (path.length == 0 || ![path hasSuffix:@".gputrace"]) {
            return @{@"ok": @NO, @"error": @"output path must end with .gputrace"};
        }

        if (!XCMainThreadResponsive(2.0)) {
            return @{
                @"ok": @NO,
                @"code": @"main_unresponsive",
                @"mainResponsive": @NO,
                @"error": @"App 主线程超过 2 秒无响应：很可能正停在调试器断点、已进入后台挂起或发生卡死。请先在 Xcode 点击 Continue 或切回前台持续渲染后再抓帧。"
            };
        }

        __block NSDictionary *armRes = nil;
        int myGen = atomic_fetch_add(&gGen, 1) + 1;
        gDoneSem = dispatch_semaphore_create(0);
        dispatch_sync(gCapQ, ^{
            XCRehookAfterStart();
            int st = atomic_load(&gState);
            if (st != 0 || [XCMgr() isCapturing]) {
                armRes = @{@"ok": @NO, @"busy": @YES, @"error": @"capture already in progress"};
                return;
            }
            gOutPath = path;
            gResult = nil;
            gLastError = nil;
            atomic_store(&gTargetFrames, count);
            atomic_store(&gDoneFrames, 0);
            atomic_store(&gScopeTime, isTime ? 1 : 0);

            if (isTime) {
                NSFileManager *fm = [NSFileManager defaultManager];
                [fm removeItemAtPath:gOutPath error:nil];
                [fm removeItemAtPath:[gOutPath stringByAppendingString:@".xcgraph.json"] error:nil];
                [fm createDirectoryAtPath:[gOutPath stringByDeletingLastPathComponent] withIntermediateDirectories:YES attributes:nil error:nil];
                pthread_mutex_lock(&gGraphLock);
                XCGraphResetLocked();
                pthread_mutex_unlock(&gGraphLock);
                MTLCaptureManager *mgr = XCMgr();
                MTLCaptureDescriptor *desc = [[MTLCaptureDescriptor alloc] init];
                desc.captureObject = XCDeviceForObject(nil);
                desc.destination = MTLCaptureDestinationGPUTraceDocument;
                desc.outputURL = [NSURL fileURLWithPath:gOutPath];
                NSError *err = nil;
                BOOL ok = [mgr startCaptureWithDescriptor:desc error:&err];
                if (!ok) {
                    XCSetResultAndIdle(@{@"ok": @NO, @"error": err.localizedDescription ?: @"startCapture failed", @"path": gOutPath}, myGen);
                    armRes = @{@"ok": @NO, @"error": err.localizedDescription ?: @"startCapture failed"};
                    return;
                }
                XCRehookAfterStart();
                atomic_store(&gState, 2);
                dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(seconds * NSEC_PER_SEC)), gCapQ, ^{
                    if (atomic_load(&gState) != 2) return;
                    atomic_store(&gState, 3);
                    XCStopCaptureInline();
                });
                armRes = @{@"ok": @YES, @"armed": @YES};
            } else {
                atomic_store(&gState, 1);
                armRes = @{@"ok": @YES, @"armed": @YES};
            }
        });
        if (!armRes || !armRes[@"ok"] || armRes[@"busy"]) return armRes ?: @{@"ok": @NO, @"error": @"arm failed"};

        double waitSec = isTime ? (seconds + 35.0) : 35.0;
        long wr = dispatch_semaphore_wait(gDoneSem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(waitSec * NSEC_PER_SEC)));
        if (wr != 0) {
            @synchronized (gCapLock) {
                atomic_fetch_add(&gGen, 1);
                if (atomic_load(&gState) != 0 && [XCMgr() isCapturing]) {
                    @try { [XCMgr() stopCapture]; } @catch (__unused NSException *e) {}
                }
                atomic_store(&gState, 0);
            }
            return @{
                @"ok": @NO,
                @"timeout": @YES,
                @"doneFrames": @(atomic_load(&gDoneFrames)),
                @"path": gOutPath ?: path,
                @"error": @"在超时内未完成抓帧（目标 App 可能停在调试器断点、在后台或画面静止未产生新的提交）。请确保 App 正在持续渲染后再抓帧"
            };
        }
        @synchronized (gCapLock) {
            return gResult ?: @{@"ok": @NO, @"error": @"empty capture result"};
        }
    } @finally {
        [gCapLock unlock];
    }
}

static void XCSendAll(int fd, const void *p, size_t n) {
    const uint8_t *b = (const uint8_t *)p;
    while (n > 0) {
        ssize_t w = send(fd, b, n, 0);
        if (w <= 0) return;
        b += w; n -= (size_t)w;
    }
}

static void XCHandleClient(int fd) {
    int one = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    struct timeval tv = {95, 0};
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    @autoreleasepool {
        NSMutableData *buf = [NSMutableData data];
        uint8_t tmp[8192];
        while (1) {
            ssize_t n = recv(fd, tmp, sizeof(tmp), 0);
            if (n <= 0) break;
            [buf appendBytes:tmp length:(NSUInteger)n];
            if (buf.length > 4 * 1024 * 1024) break;
            while (1) {
                NSRange r = [buf rangeOfData:[NSData dataWithBytes:"\n" length:1] options:0 range:NSMakeRange(0, buf.length)];
                if (r.location == NSNotFound) break;
                NSData *line = [buf subdataWithRange:NSMakeRange(0, r.location)];
                [buf replaceBytesInRange:NSMakeRange(0, r.location + 1) withBytes:NULL length:0];
                if (line.length == 0) continue;
                NSDictionary *req = [NSJSONSerialization JSONObjectWithData:line options:0 error:nil];
                if (![req isKindOfClass:[NSDictionary class]]) continue;
                NSString *cmd = [req[@"cmd"] description];
                NSDictionary *resp;
                @try {
                    if ([cmd isEqualToString:@"status"]) resp = XCStatus();
                    else if ([cmd isEqualToString:@"capture"]) resp = XCDoCapture(req);
                    else resp = @{@"ok": @NO, @"error": @"unknown cmd"};
                } @catch (NSException *e) {
                    resp = @{@"ok": @NO, @"error": e.reason ?: @"helper exception"};
                }
                NSData *out = [NSJSONSerialization dataWithJSONObject:resp options:0 error:nil];
                if (out) {
                    XCSendAll(fd, out.bytes, out.length);
                    XCSendAll(fd, "\n", 1);
                }
            }
        }
    }
    close(fd);
}

static void XCStartServer(void) {
    int sfd = socket(AF_INET, SOCK_STREAM, 0);
    if (sfd < 0) return;
    int one = 1;
    setsockopt(sfd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = 0;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (bind(sfd, (struct sockaddr *)&addr, sizeof(addr)) != 0 || listen(sfd, 16) != 0) {
        close(sfd);
        return;
    }
    socklen_t alen = sizeof(addr);
    getsockname(sfd, (struct sockaddr *)&addr, &alen);
    int port = ntohs(addr.sin_port);
    const char *envB = getenv("XC_CAP_BUNDLE");
    NSString *bundle = envB ? [NSString stringWithUTF8String:envB] : nil;
    if (!bundle.length) bundle = [[NSBundle mainBundle] bundleIdentifier] ?: @"unknown";
    NSString *infoPath = [NSString stringWithFormat:@"/tmp/xc_gpu_helper_%@.json", bundle];
    NSDictionary *info = @{@"pid": @(getpid()), @"port": @(port), @"bundle": bundle};
    NSData *d = [NSJSONSerialization dataWithJSONObject:info options:0 error:nil];
    [d writeToFile:infoPath atomically:YES];
    NSLog(@"[XCCapHelper] listening 127.0.0.1:%d bundle=%@", port, bundle);
    while (1) {
        int cfd = accept(sfd, NULL, NULL);
        if (cfd < 0) { usleep(50000); continue; }
        [NSThread detachNewThreadWithBlock:^{ XCHandleClient(cfd); }];
    }
}

__attribute__((constructor))
static void XCInit(void) {
    gCapQ = dispatch_queue_create("com.xcross.gpucap.helper", DISPATCH_QUEUE_SERIAL);
    gCapLock = [[NSLock alloc] init];
    gOrigMethods = [NSMutableDictionary dictionary];
    pthread_mutex_lock(&gGraphLock);
    XCGraphResetLocked();
    pthread_mutex_unlock(&gGraphLock);
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        if (!gDevice) gDevice = MTLCreateSystemDefaultDevice();
        XCEnsureHooks();
        XCStartServer();
    });
}
