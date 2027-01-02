#import <Foundation/Foundation.h>
#import <CoreGraphics/CoreGraphics.h>

NS_ASSUME_NONNULL_BEGIN

@interface XCInputEngine : NSObject
@property (nonatomic, copy, readonly) NSString *udid;

+ (nullable instancetype)sharedForUDID:(NSString *)udid;
+ (void)resetClientForUDID:(NSString *)udid;
+ (void)invalidateForUDID:(NSString *)udid;
+ (void)requestKeyframe:(NSString *)udid;
+ (BOOL)consumeKeyframeRequest:(NSString *)udid;

- (NSDictionary *)handleInput:(NSDictionary *)body;
- (void)handleInputAsync:(NSDictionary *)body;
- (NSDictionary *)tapAtX:(CGFloat)x y:(CGFloat)y;
- (NSDictionary *)swipeFromX1:(CGFloat)x1 y1:(CGFloat)y1 toX2:(CGFloat)x2 y2:(CGFloat)y2 durationMs:(double)durationMs edge:(uint32_t)edge;
- (NSDictionary *)pressButton:(NSString *)name error:(NSString * _Nullable * _Nullable)errOut;
- (NSDictionary *)rotateToOrientation:(id)orientation;
- (BOOL)ensureHardwareKeyboard;

@end

NS_ASSUME_NONNULL_END
