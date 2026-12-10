#import "PhonePilotProbe.h"
#import <UIKit/UIKit.h>
#import <arpa/inet.h>
#import <dlfcn.h>
#import <netinet/in.h>
#import <sys/socket.h>
#import <unistd.h>

static const NSInteger kPPDefaultPort = 18999;

typedef int (*PPLlvmWriteFileFn)(void);
typedef void (*PPLlvmSetFilenameFn)(const char *);
typedef void (*PPLlvmResetCountersFn)(void);

static int gPPListenFD = -1;
static BOOL gPPRunning = NO;
static NSInteger gPPActivePort = 18999;
static NSMutableDictionary<NSString *, PhonePilotExtensionHandler> *gPPExtensions = nil;
static dispatch_queue_t gPPAcceptQueue = nil;
static dispatch_queue_t gPPWorkerQueue = nil;
static dispatch_queue_t gPPExtLockQueue = nil;

@implementation PhonePilotProbe

#if DEBUG
+ (void)load {
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        [[NSNotificationCenter defaultCenter] addObserverForName:UIApplicationDidFinishLaunchingNotification
                                                          object:nil
                                                           queue:nil
                                                      usingBlock:^(__unused NSNotification *note) {
            NSString *envPort = NSProcessInfo.processInfo.environment[@"PP_PROBE_PORT"];
            NSInteger port = envPort.integerValue > 0 ? envPort.integerValue : kPPDefaultPort;
            [PhonePilotProbe startOnPort:port];
        }];
    });
}
#endif

+ (void)ensureQueues {
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        gPPExtensions = [NSMutableDictionary dictionary];
        gPPAcceptQueue = dispatch_queue_create("io.phonepilot.probe.accept", DISPATCH_QUEUE_SERIAL);
        gPPWorkerQueue = dispatch_queue_create("io.phonepilot.probe.worker", DISPATCH_QUEUE_CONCURRENT);
        gPPExtLockQueue = dispatch_queue_create("io.phonepilot.probe.ext", DISPATCH_QUEUE_SERIAL);
    });
}

+ (void)registerAction:(NSString *)action handler:(PhonePilotExtensionHandler)handler {
    if (action.length == 0 || handler == nil) {
        return;
    }
    [self ensureQueues];
    NSString *key = [action stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    dispatch_sync(gPPExtLockQueue, ^{
        gPPExtensions[key] = [handler copy];
    });
}

+ (void)unregisterAction:(NSString *)action {
    if (action.length == 0) {
        return;
    }
    [self ensureQueues];
    NSString *key = [action stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    dispatch_sync(gPPExtLockQueue, ^{
        [gPPExtensions removeObjectForKey:key];
    });
}

+ (BOOL)isRunning {
    return gPPRunning;
}

+ (NSInteger)activePort {
    return gPPActivePort;
}

+ (BOOL)startOnPort:(NSInteger)port {
#if !DEBUG
    return NO;
#else
    [self ensureQueues];
    @synchronized (self) {
        if (gPPRunning) {
            return YES;
        }
        NSInteger targetPort = port > 0 ? port : kPPDefaultPort;
        int fd = socket(AF_INET, SOCK_STREAM, 0);
        if (fd < 0) {
            return NO;
        }
        int yes = 1;
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));

        struct sockaddr_in addr;
        memset(&addr, 0, sizeof(addr));
        addr.sin_family = AF_INET;
        addr.sin_port = htons((uint16_t)targetPort);
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);

        if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
            close(fd);
            return NO;
        }
        if (listen(fd, 16) < 0) {
            close(fd);
            return NO;
        }

        struct sockaddr_in bound;
        socklen_t boundLen = sizeof(bound);
        if (getsockname(fd, (struct sockaddr *)&bound, &boundLen) == 0) {
            gPPActivePort = ntohs(bound.sin_port);
        } else {
            gPPActivePort = targetPort;
        }
        gPPListenFD = fd;
        gPPRunning = YES;

        dispatch_async(gPPAcceptQueue, ^{
            while (gPPRunning && gPPListenFD >= 0) {
                struct sockaddr_in cli;
                socklen_t cliLen = sizeof(cli);
                int clientFD = accept(gPPListenFD, (struct sockaddr *)&cli, &cliLen);
                if (clientFD < 0) {
                    continue;
                }
                dispatch_async(gPPWorkerQueue, ^{
                    [self handleClientFD:clientFD];
                });
            }
        });
        return YES;
    }
#endif
}

+ (void)stop {
    @synchronized (self) {
        gPPRunning = NO;
        if (gPPListenFD >= 0) {
            close(gPPListenFD);
            gPPListenFD = -1;
        }
    }
}

#if defined(PP_LLVM_COVERAGE) && PP_LLVM_COVERAGE
extern int __llvm_profile_write_file(void);
extern void __llvm_profile_set_filename(const char *Name);
extern void __llvm_profile_reset_counters(void);
#endif

+ (BOOL)isLlvmCoverageCapable {
#if defined(PP_LLVM_COVERAGE) && PP_LLVM_COVERAGE
    return YES;
#else
    return dlsym(RTLD_DEFAULT, "__llvm_profile_write_file") != NULL;
#endif
}

+ (nullable NSData *)dumpLlvmProfrawWithReset:(BOOL)reset {
    @synchronized (self) {
        NSString *tmpPath = [NSTemporaryDirectory() stringByAppendingPathComponent:
                             [NSString stringWithFormat:@"pp_cov_%@.profraw", NSUUID.UUID.UUIDString]];
#if defined(PP_LLVM_COVERAGE) && PP_LLVM_COVERAGE
        __llvm_profile_set_filename(tmpPath.UTF8String);
        int rc = __llvm_profile_write_file();
        if (rc != 0) {
            return nil;
        }
        NSData *data = [NSData dataWithContentsOfFile:tmpPath];
        [[NSFileManager defaultManager] removeItemAtPath:tmpPath error:nil];
        if (reset) {
            __llvm_profile_reset_counters();
        }
        return data;
#else
        PPLlvmWriteFileFn writeFn = (PPLlvmWriteFileFn)dlsym(RTLD_DEFAULT, "__llvm_profile_write_file");
        if (writeFn == NULL) {
            return nil;
        }
        PPLlvmSetFilenameFn setNameFn = (PPLlvmSetFilenameFn)dlsym(RTLD_DEFAULT, "__llvm_profile_set_filename");
        if (setNameFn != NULL) {
            setNameFn(tmpPath.UTF8String);
        }
        int rc = writeFn();
        if (rc != 0) {
            return nil;
        }
        NSData *data = [NSData dataWithContentsOfFile:tmpPath];
        [[NSFileManager defaultManager] removeItemAtPath:tmpPath error:nil];
        if (reset) {
            PPLlvmResetCountersFn resetFn = (PPLlvmResetCountersFn)dlsym(RTLD_DEFAULT, "__llvm_profile_reset_counters");
            if (resetFn != NULL) {
                resetFn();
            }
        }
        return data;
#endif
    }
}

+ (void)handleClientFD:(int)clientFD {
    int noSigPipe = 1;
    setsockopt(clientFD, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, sizeof(noSigPipe));
    struct timeval tv;
    tv.tv_sec = 5;
    tv.tv_usec = 0;
    setsockopt(clientFD, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

    NSMutableData *raw = [NSMutableData data];
    uint8_t buf[4096];
    NSRange headerEnd = NSMakeRange(NSNotFound, 0);
    NSData *sep = [@"\r\n\r\n" dataUsingEncoding:NSUTF8StringEncoding];
    NSInteger contentLength = 0;

    while (raw.length < 2 * 1024 * 1024) {
        ssize_t n = recv(clientFD, buf, sizeof(buf), 0);
        if (n <= 0) {
            break;
        }
        [raw appendBytes:buf length:(NSUInteger)n];
        if (headerEnd.location == NSNotFound) {
            headerEnd = [raw rangeOfData:sep options:0 range:NSMakeRange(0, raw.length)];
            if (headerEnd.location != NSNotFound) {
                NSString *hdrStr = [[NSString alloc] initWithData:[raw subdataWithRange:NSMakeRange(0, headerEnd.location)]
                                                         encoding:NSUTF8StringEncoding];
                for (NSString *line in [hdrStr componentsSeparatedByString:@"\r\n"]) {
                    if ([line.lowercaseString hasPrefix:@"content-length:"]) {
                        contentLength = [[line substringFromIndex:15] integerValue];
                    }
                }
            }
        }
        if (headerEnd.location != NSNotFound) {
            NSUInteger bodyStart = headerEnd.location + headerEnd.length;
            if ((NSInteger)(raw.length - bodyStart) >= contentLength) {
                break;
            }
        }
    }

    if (headerEnd.location == NSNotFound) {
        close(clientFD);
        return;
    }

    NSString *headerText = [[NSString alloc] initWithData:[raw subdataWithRange:NSMakeRange(0, headerEnd.location)]
                                                 encoding:NSUTF8StringEncoding];
    NSArray<NSString *> *headerLines = [headerText componentsSeparatedByString:@"\r\n"];
    NSArray<NSString *> *reqParts = [headerLines.firstObject componentsSeparatedByString:@" "];
    if (reqParts.count < 2) {
        [self sendJSON:@"{\"ok\":false,\"error\":\"bad_request\"}" status:400 toFD:clientFD];
        close(clientFD);
        return;
    }

    NSString *method = reqParts[0].uppercaseString;
    NSString *target = reqParts[1];
    NSString *path = target;
    NSString *query = @"";
    NSRange qRange = [target rangeOfString:@"?"];
    if (qRange.location != NSNotFound) {
        path = [target substringToIndex:qRange.location];
        query = [target substringFromIndex:qRange.location + 1];
    }

    NSUInteger bodyStart = headerEnd.location + headerEnd.length;
    NSData *bodyData = (raw.length > bodyStart) ? [raw subdataWithRange:NSMakeRange(bodyStart, raw.length - bodyStart)] : [NSData data];
    NSString *bodyStr = [[NSString alloc] initWithData:bodyData encoding:NSUTF8StringEncoding] ?: @"";

    if ([path isEqualToString:@"/pp/v1/ping"] && ([method isEqualToString:@"GET"] || [method isEqualToString:@"POST"])) {
        __block NSArray<NSString *> *extKeys = @[];
        dispatch_sync(gPPExtLockQueue, ^{
            extKeys = [gPPExtensions.allKeys sortedArrayUsingSelector:@selector(compare:)];
        });
        NSDictionary *payload = @{
            @"ok": @YES,
            @"protocol": @"pp/v1",
            @"platform": @"ios",
            @"port": @(gPPActivePort),
            @"coverage_capable": @([self isLlvmCoverageCapable]),
            @"extensions": extKeys ?: @[]
        };
        NSData *jsonData = [NSJSONSerialization dataWithJSONObject:payload options:0 error:nil];
        NSString *jsonStr = [[NSString alloc] initWithData:jsonData encoding:NSUTF8StringEncoding] ?: @"{\"ok\":true}";
        [self sendJSON:jsonStr status:200 toFD:clientFD];
    } else if ([path isEqualToString:@"/pp/v1/coverage/dump"] && ([method isEqualToString:@"POST"] || [method isEqualToString:@"GET"])) {
        if (![self isLlvmCoverageCapable]) {
            [self sendJSON:@"{\"ok\":true,\"enabled\":false,\"reason\":\"llvm_profile_runtime_not_present\"}" status:200 toFD:clientFD];
        } else {
            BOOL reset = [query containsString:@"reset=true"] || [query containsString:@"reset=1"];
            NSData *profraw = [self dumpLlvmProfrawWithReset:reset];
            if (profraw.length > 0) {
                [self sendBinary:profraw format:@"llvm-profraw" toFD:clientFD];
            } else {
                [self sendJSON:@"{\"ok\":false,\"error\":\"llvm_profile_dump_failed\"}" status:500 toFD:clientFD];
            }
        }
    } else if ([path hasPrefix:@"/pp/v1/ext/"] && [method isEqualToString:@"POST"]) {
        NSString *action = [path substringFromIndex:11];
        __block PhonePilotExtensionHandler handler = nil;
        dispatch_sync(gPPExtLockQueue, ^{
            handler = gPPExtensions[action];
        });
        if (handler == nil) {
            [self sendJSON:@"{\"ok\":false,\"error\":\"extension_not_registered\"}" status:404 toFD:clientFD];
        } else {
            NSString *resp = handler(bodyStr);
            [self sendJSON:(resp.length > 0 ? resp : @"{\"ok\":true}") status:200 toFD:clientFD];
        }
    } else {
        [self sendJSON:@"{\"ok\":false,\"error\":\"not_found\"}" status:404 toFD:clientFD];
    }

    close(clientFD);
}

+ (void)sendAllBytes:(const uint8_t *)bytes length:(NSUInteger)length toFD:(int)fd {
    NSUInteger sent = 0;
    while (sent < length) {
        ssize_t n = send(fd, bytes + sent, length - sent, 0);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            break;
        }
        if (n == 0) {
            break;
        }
        sent += (NSUInteger)n;
    }
}

+ (void)sendJSON:(NSString *)json status:(int)status toFD:(int)fd {
    NSData *body = [json dataUsingEncoding:NSUTF8StringEncoding] ?: [NSData data];
    NSString *hdr = [NSString stringWithFormat:
                     @"HTTP/1.1 %d OK\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: %lu\r\nConnection: close\r\n\r\n",
                     status, (unsigned long)body.length];
    NSData *hdrData = [hdr dataUsingEncoding:NSUTF8StringEncoding];
    [self sendAllBytes:(const uint8_t *)hdrData.bytes length:hdrData.length toFD:fd];
    if (body.length > 0) {
        [self sendAllBytes:(const uint8_t *)body.bytes length:body.length toFD:fd];
    }
}

+ (void)sendBinary:(NSData *)body format:(NSString *)fmt toFD:(int)fd {
    NSString *hdr = [NSString stringWithFormat:
                     @"HTTP/1.1 200 OK\r\n"
                     @"Content-Type: application/octet-stream\r\n"
                     @"X-PP-Coverage-Format: %@\r\n"
                     @"Content-Length: %lu\r\n"
                     @"Connection: close\r\n\r\n",
                     fmt, (unsigned long)body.length];
    NSData *hdrData = [hdr dataUsingEncoding:NSUTF8StringEncoding];
    [self sendAllBytes:(const uint8_t *)hdrData.bytes length:hdrData.length toFD:fd];
    if (body.length > 0) {
        [self sendAllBytes:(const uint8_t *)body.bytes length:body.length toFD:fd];
    }
}

@end
