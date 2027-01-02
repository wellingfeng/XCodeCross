#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

NSArray<NSDictionary *> *XCListSimDevices(void);
NSObject * _Nullable XCDeviceForUDID(NSString *udid);
id _Nullable XCKVC(id obj, NSString *key);
BOOL XCKVCSet(id obj, NSString *key, id _Nullable val);
id _Nullable XCMsg0(id obj, NSString *selName);
id _Nullable XCMsg1(id obj, NSString *selName, id a1);
BOOL XCInvokeVoidSel(id obj, NSString *selName);
BOOL XCLaunchAppViaSimDevice(NSObject *dev, NSString *bid, NSDictionary *options, int32_t *pidOut, NSString * _Nullable * _Nullable errOut);
BOOL XCTerminateAppViaSimDevice(NSObject *dev, NSString *bid, NSString * _Nullable * _Nullable errOut);
BOOL XCOpenURLViaSimDevice(NSObject *dev, NSString *url, NSString * _Nullable * _Nullable errOut);

NS_ASSUME_NONNULL_END
