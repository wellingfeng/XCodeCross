#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

@interface XCHTTPServer : NSObject
+ (BOOL)startOnPort:(uint16_t)port tokenFile:(NSString *)tokenFile error:(NSString * _Nullable * _Nullable)errOut;
@end

NS_ASSUME_NONNULL_END
