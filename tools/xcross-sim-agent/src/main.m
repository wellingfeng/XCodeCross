#import <Foundation/Foundation.h>
#import "HTTPServer.h"
#import "ObjCGuard.h"
#import "SimCommon.h"
#import <dlfcn.h>
#include <signal.h>
#include <unistd.h>

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        setvbuf(stdout, NULL, _IOLBF, 0);
        signal(SIGPIPE, SIG_IGN);

        uint16_t port = 18799;
        NSString *tokenFile = @"/Users/fengwei/Library/Application Support/XCrossSimAgent/token";
        for (int i = 1; i < argc; i++) {
            NSString *arg = @(argv[i]);
            if ([arg isEqualToString:@"--port"] && i + 1 < argc) {
                port = (uint16_t)atoi(argv[++i]);
            } else if ([arg isEqualToString:@"--token-file"] && i + 1 < argc) {
                tokenFile = @(argv[++i]);
            }
        }

        if (!getenv("DEVELOPER_DIR")) {
            setenv("DEVELOPER_DIR", "/Applications/Xcode.app/Contents/Developer", 0);
        }
        if (!getenv("PATH")) {
            setenv("PATH", "/usr/bin:/bin:/usr/sbin:/sbin", 0);
        }

        NSString *coreSim = [NSString stringWithFormat:@"%@/Library/PrivateFrameworks/CoreSimulator.framework/CoreSimulator", XCDeveloperDir()];
        NSString *simKit = [NSString stringWithFormat:@"%@/Library/PrivateFrameworks/SimulatorKit.framework/SimulatorKit", XCDeveloperDir()];
        NSArray *coreCandidates = @[
            coreSim,
            @"/Library/Developer/PrivateFrameworks/CoreSimulator.framework/CoreSimulator",
            @"/Applications/Xcode.app/Contents/SharedFrameworks/CoreSimulator.framework/CoreSimulator",
            @"/Applications/Xcode.app/Contents/Developer/Library/PrivateFrameworks/CoreSimulator.framework/CoreSimulator"
        ];
        void *h1 = NULL;
        for (NSString *p in coreCandidates) {
            h1 = dlopen(p.fileSystemRepresentation, RTLD_NOW | RTLD_GLOBAL);
            if (h1) break;
        }
        if (!h1) {
            const char *e = dlerror();
            fprintf(stderr, "FATAL: CoreSimulator dlopen failed: %s\n", e ? e : "unknown");
            return 2;
        }
        NSArray *skCandidates = @[
            simKit,
            @"/Applications/Xcode.app/Contents/Developer/Library/PrivateFrameworks/SimulatorKit.framework/SimulatorKit",
            @"/Applications/Xcode.app/Contents/SharedFrameworks/SimulatorKit.framework/SimulatorKit"
        ];
        for (NSString *p in skCandidates) {
            if (dlopen(p.fileSystemRepresentation, RTLD_NOW | RTLD_GLOBAL)) break;
        }
        dlopen("/System/Library/PrivateFrameworks/AccessibilityPlatformTranslation.framework/AccessibilityPlatformTranslation", RTLD_NOW | RTLD_GLOBAL);

        NSArray *devs = XCListSimDevices();
        XCLog(@"XCrossSimAgent starting pid=%d port=%d devices=%lu", getpid(), port, (unsigned long)devs.count);

        NSString *err = nil;
        if (![XCHTTPServer startOnPort:port tokenFile:tokenFile error:&err]) {
            XCLog(@"HTTP server start failed: %@", err);
            return 3;
        }
        [[NSRunLoop mainRunLoop] run];
    }
    return 0;
}
