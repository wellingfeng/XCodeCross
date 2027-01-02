#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

@interface XCAXBridge : NSObject
+ (NSDictionary *)axTreeForUDID:(NSString *)udid;
+ (NSDictionary *)tapLabel:(NSString *)label onUDID:(NSString *)udid;
+ (NSDictionary *)hitTestAtX:(double)nx y:(double)ny onUDID:(NSString *)udid;
+ (NSDictionary *)tapAlertButtonMatching:(NSArray<NSString *> *)labels onUDID:(NSString *)udid;
@end

NS_ASSUME_NONNULL_END
