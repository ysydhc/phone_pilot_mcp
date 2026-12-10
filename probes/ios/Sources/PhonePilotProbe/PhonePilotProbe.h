#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

typedef NSString * _Nullable (^PhonePilotExtensionHandler)(NSString *jsonBody);

/// Zero-dependency companion HTTP probe for iOS Debug builds (`/pp/v1/...`).
@interface PhonePilotProbe : NSObject

/// Start loopback HTTP probe server on `port` (default 18999 when port <= 0).
+ (BOOL)startOnPort:(NSInteger)port;

/// Stop the probe server if running.
+ (void)stop;

/// Whether the probe server is currently listening.
+ (BOOL)isRunning;

/// Active bound port.
+ (NSInteger)activePort;

/// Register a custom handler for `POST /pp/v1/ext/<action>`.
+ (void)registerAction:(NSString *)action handler:(PhonePilotExtensionHandler)handler;

/// Unregister a previously registered extension handler.
+ (void)unregisterAction:(NSString *)action;

@end

NS_ASSUME_NONNULL_END
