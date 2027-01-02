#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

NSDictionary *XCGetLogs(NSString *udid, unsigned long long sinceSeq);
NSDictionary *XCResetLogs(NSString *udid);
NSDictionary *XCGetCrashes(NSString *udid);
NSString * _Nullable XCCrashFileContent(NSString *udid, NSString *pathOrName);
void XCInvalidateLogMonitor(NSString *udid);

NS_ASSUME_NONNULL_END
