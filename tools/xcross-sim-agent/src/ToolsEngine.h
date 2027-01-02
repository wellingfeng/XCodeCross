#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

NSDictionary * _Nullable XCDispatchTool(NSString *toolName, NSString *udid, NSDictionary *params);
NSDictionary *XCLifecycleBoot(NSString *udid);
NSDictionary *XCLifecycleShutdown(NSString *udid);
NSString *XCRecordingPath(NSString *udid);

NS_ASSUME_NONNULL_END
