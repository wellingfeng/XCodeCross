#import <Foundation/Foundation.h>
#import <CoreVideo/CoreVideo.h>

NS_ASSUME_NONNULL_BEGIN

@interface XCFrameSource : NSObject
@property (nonatomic, copy, readonly) NSString *udid;
@property (nonatomic, strong, readonly) NSObject *device;

+ (instancetype)sharedForUDID:(NSString *)udid;
+ (void)invalidateForUDID:(NSString *)udid;

- (BOOL)start;
- (void)stop;
- (CVPixelBufferRef _Nullable)copyLatestPixelBufferGen:(uint64_t * _Nullable)genOut;
- (CVPixelBufferRef _Nullable)waitForFrameAfterGen:(uint64_t)afterGen timeout:(NSTimeInterval)timeout genOut:(uint64_t * _Nullable)genOut;
- (CVPixelBufferRef _Nullable)copyStreamPixelBufferGen:(uint64_t * _Nullable)genOut maxWidth:(int)maxWidth;
- (CVPixelBufferRef _Nullable)waitForStreamFrameAfterGen:(uint64_t)afterGen timeout:(NSTimeInterval)timeout maxWidth:(int)maxWidth genOut:(uint64_t * _Nullable)genOut;
- (NSData * _Nullable)streamJPEGDataWithMaxWidth:(int)maxWidth quality:(CGFloat)quality genOut:(uint64_t * _Nullable)genOut;
- (NSData * _Nullable)screenshotDataOfType:(NSString *)type quality:(CGFloat)quality;
- (NSDictionary *)diagnostics;
@end

@interface XCH264Encoder : NSObject
- (instancetype)initWithBitrate:(int64_t)bitrate;
- (instancetype)initWithBitrate:(int64_t)bitrate fps:(int32_t)fps;
- (nullable NSDictionary *)encodePixelBuffer:(CVPixelBufferRef)pb forceKeyframe:(BOOL)forceKeyframe;
@end

NS_ASSUME_NONNULL_END
