#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

extern NSString * const XCProtectedUDIDStr;

BOOL XCIsProtectedUDID(NSString * _Nullable udid);
NSString *XCDeveloperDir(void);

@interface XCProcResult : NSObject
@property (nonatomic) int rc;
@property (nonatomic) BOOL timedOut;
@property (nonatomic) BOOL launchFailed;
@property (nonatomic, copy) NSString *errorMessage;
@property (nonatomic, strong) NSData *outData;
@property (nonatomic, strong) NSData *errData;
- (NSString *)outString;
- (NSString *)errString;
- (NSDictionary *)asDict;
@end

XCProcResult *XCRunProcess(NSString *launchPath, NSArray<NSString *> *args, NSData * _Nullable stdinData, NSTimeInterval timeoutSec, BOOL sigintOnTimeout);
XCProcResult *XCSimctl(NSArray<NSString *> *args, NSString * _Nullable stdinText, NSTimeInterval timeoutSec);

NSData *XCJSONData(id obj);
id _Nullable XCJSONParse(NSData *data);

void XCLog(NSString *fmt, ...);
BOOL XCPostDarwinNotify(id device, NSString *name);
CGFloat XCDeviceScreenScale(NSObject *dev);
CGSize XCDeviceMainScreenSize(NSObject *dev);

void XCRegisterOrientationTracking(NSString *udid);
void XCNoteRotationRequest(NSString *udid, int gseOrient);
int XCCurrentGSEventOrient(NSString *udid);
int XCCurrentRotateCCWQuarters(NSString *udid);
NSString *XCDeviceOrientationNameString(NSString *udid);
NSDictionary *XCHIDBackendInfo(void);

NS_ASSUME_NONNULL_END
