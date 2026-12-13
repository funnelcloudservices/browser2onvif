// b2o-screencap: ScreenCaptureKit helper for Browser2ONVIF.
//
// Lists the Mac's displays and app windows, and streams one of them as JPEG frames on stdout so the
// Python engine can feed the same ffmpeg -> RTSP/ONVIF pipeline it uses for webpage cameras.
//
//   b2o-screencap --check-permission         {"granted": true|false}
//   b2o-screencap --request-permission       {"granted": true|false}  (shows the macOS prompt once)
//   b2o-screencap --list                     {"displays": [...], "windows": [...]}
//   b2o-screencap --capture-display <id>  [options]
//   b2o-screencap --capture-window  <id>  [--app <bundle id or name>] [--title <substring>] [options]
//       --fps <5-30> (15)  --width <W> (1280)  --height <H> (720)  --quality <0.1-1.0> (0.75)
//       --no-cursor        hide the mouse pointer
//       --exit-on-stdin-eof  quit when the parent closes our stdin (orphan protection)
//   b2o-screencap --capture-audio-pid <pid> [--sample-rate 48000] [--channels 2] [--exit-on-stdin-eof]
//       one Chrome's audio (that process and its children) as raw float32 PCM on stdout (macOS 13+)
//
// Frame protocol on stdout: 4-byte big-endian uint32 length, then that many bytes of JPEG. Nothing else
// is ever written to stdout in capture mode; all diagnostics go to stderr.
//
// Exit status: 0 stopped normally, 2 bad options, 3 window/display not found or closed,
//              4 Screen Recording permission missing, 5 macOS older than 12.3, 6 capture failed.
//
// Build (see build_app.sh):
//   clang -fobjc-arc -O2 -mmacosx-version-min=12.3 -arch arm64 -Wall -Wno-unused-parameter \
//     -framework ScreenCaptureKit -framework CoreGraphics -framework CoreMedia -framework CoreVideo \
//     -framework ImageIO -framework Foundation -framework AppKit screen_capture.m -o b2o-screencap

#import <AppKit/AppKit.h>
#import <CoreGraphics/CoreGraphics.h>
#import <CoreMedia/CoreMedia.h>
#import <CoreVideo/CoreVideo.h>
#import <Foundation/Foundation.h>
#import <ImageIO/ImageIO.h>
#import <ScreenCaptureKit/ScreenCaptureKit.h>

#include <errno.h>
#include <libproc.h>
#include <math.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/uio.h>
#include <unistd.h>

enum {
    B2OExitOK = 0,
    B2OExitUsage = 2,
    B2OExitNotFound = 3,
    B2OExitPermission = 4,
    B2OExitUnsupported = 5,
    B2OExitFailed = 6,
};

static const uint32_t B2OMaxFrameBytes = 16u * 1024u * 1024u;

// ---------------------------------------------------------------------------------------------
// Small utilities
// ---------------------------------------------------------------------------------------------

static void B2OLog(NSString *format, ...) NS_FORMAT_FUNCTION(1, 2);
static void B2OLog(NSString *format, ...) {
    va_list args;
    va_start(args, format);
    NSString *text = [[NSString alloc] initWithFormat:format arguments:args];
    va_end(args);
    fprintf(stderr, "b2o-screencap: %s\n", text.UTF8String ?: "");
    fflush(stderr);
}

static void B2OPrintJSON(id object) {
    NSError *error = nil;
    NSData *data = [NSJSONSerialization dataWithJSONObject:object
                                                   options:NSJSONWritingWithoutEscapingSlashes
                                                     error:&error];
    if (data == nil) {
        B2OLog(@"Could not encode JSON: %@", error.localizedDescription);
        fputs("{}\n", stdout);
    } else {
        fwrite(data.bytes, 1, data.length, stdout);
        fputc('\n', stdout);
    }
    fflush(stdout);
}

// Writes the whole buffer to stdout. If the reader has gone away there is nobody to stream to.
static void B2OWriteAll(const struct iovec *parts, int count) {
    struct iovec local[2];
    if (count > 2) {
        count = 2;
    }
    memcpy(local, parts, sizeof(struct iovec) * (size_t)count);
    struct iovec *cursor = local;
    while (count > 0) {
        ssize_t written = writev(STDOUT_FILENO, cursor, count);
        if (written < 0) {
            if (errno == EINTR) {
                continue;
            }
            B2OLog(@"Output closed (%s); stopping.", strerror(errno));
            exit(B2OExitOK);
        }
        size_t left = (size_t)written;
        while (count > 0 && left >= cursor->iov_len) {
            left -= cursor->iov_len;
            cursor++;
            count--;
        }
        if (count > 0 && left > 0) {
            cursor->iov_base = (uint8_t *)cursor->iov_base + left;
            cursor->iov_len -= left;
        }
    }
}

static void B2OWriteFrame(NSData *jpeg) {
    if (jpeg.length == 0 || jpeg.length > B2OMaxFrameBytes) {
        return;
    }
    uint32_t header = CFSwapInt32HostToBig((uint32_t)jpeg.length);
    struct iovec parts[2];
    parts[0].iov_base = &header;
    parts[0].iov_len = sizeof(header);
    parts[1].iov_base = (void *)jpeg.bytes;
    parts[1].iov_len = jpeg.length;
    B2OWriteAll(parts, 2);
}

// Waits for a semaphore while letting the main run loop service any callbacks scheduled on it.
static BOOL B2OWait(dispatch_semaphore_t semaphore, NSTimeInterval timeout) {
    NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:timeout];
    while (dispatch_semaphore_wait(semaphore, DISPATCH_TIME_NOW) != 0) {
        if (deadline.timeIntervalSinceNow <= 0) {
            return NO;
        }
        NSDate *slice = [NSDate dateWithTimeIntervalSinceNow:0.02];
        if (![[NSRunLoop currentRunLoop] runMode:NSDefaultRunLoopMode beforeDate:slice]) {
            usleep(20000);
        }
    }
    return YES;
}

static CGColorSpaceRef B2OColorSpace(void) {
    static CGColorSpaceRef space = NULL;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        space = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    });
    return space;
}

// BGRA pixel buffer -> JPEG bytes, entirely in memory.
static NSData *B2OEncodeJPEG(CVPixelBufferRef pixels, double quality) {
    if (CVPixelBufferLockBaseAddress(pixels, kCVPixelBufferLock_ReadOnly) != kCVReturnSuccess) {
        return nil;
    }
    NSData *result = nil;
    void *base = CVPixelBufferGetBaseAddress(pixels);
    size_t width = CVPixelBufferGetWidth(pixels);
    size_t height = CVPixelBufferGetHeight(pixels);
    size_t stride = CVPixelBufferGetBytesPerRow(pixels);
    CGContextRef context = NULL;
    if (base != NULL && width > 0 && height > 0) {
        context = CGBitmapContextCreate(base, width, height, 8, stride, B2OColorSpace(),
                                        (CGBitmapInfo)kCGImageAlphaNoneSkipFirst | kCGBitmapByteOrder32Little);
    }
    CGImageRef image = context != NULL ? CGBitmapContextCreateImage(context) : NULL;
    if (image != NULL) {
        CFMutableDataRef data = CFDataCreateMutable(kCFAllocatorDefault, 0);
        CGImageDestinationRef destination =
            data != NULL ? CGImageDestinationCreateWithData(data, CFSTR("public.jpeg"), 1, NULL) : NULL;
        if (destination != NULL) {
            NSDictionary *properties = @{(__bridge NSString *)kCGImageDestinationLossyCompressionQuality : @(quality)};
            CGImageDestinationAddImage(destination, image, (__bridge CFDictionaryRef)properties);
            if (CGImageDestinationFinalize(destination)) {
                result = (__bridge_transfer NSData *)data;
                data = NULL;
            }
            CFRelease(destination);
        }
        if (data != NULL) {
            CFRelease(data);
        }
        CGImageRelease(image);
    }
    if (context != NULL) {
        CGContextRelease(context);
    }
    CVPixelBufferUnlockBaseAddress(pixels, kCVPixelBufferLock_ReadOnly);
    return result;
}

// Largest even-sized box with the source's aspect ratio that fits in maxW x maxH.
static void B2OFitSize(double sourceWidth, double sourceHeight, size_t maxWidth, size_t maxHeight,
                       size_t *outWidth, size_t *outHeight) {
    if (sourceWidth < 1 || sourceHeight < 1) {
        sourceWidth = (double)maxWidth;
        sourceHeight = (double)maxHeight;
    }
    double scale = fmin((double)maxWidth / sourceWidth, (double)maxHeight / sourceHeight);
    size_t width = (size_t)floor(sourceWidth * scale) & ~(size_t)1;
    size_t height = (size_t)floor(sourceHeight * scale) & ~(size_t)1;
    if (width < 16) {
        width = 16;
    }
    if (height < 16) {
        height = 16;
    }
    *outWidth = width;
    *outHeight = height;
}

static NSString *B2OScreenModelName(CGDirectDisplayID displayID) {
    for (NSScreen *screen in [NSScreen screens]) {
        NSNumber *number = screen.deviceDescription[@"NSScreenNumber"];
        if (number != nil && number.unsignedIntValue == displayID) {
            return screen.localizedName;
        }
    }
    return nil;
}

static BOOL B2OParseLong(const char *text, long minimum, long maximum, long *out) {
    if (text == NULL || *text == '\0') {
        return NO;
    }
    char *end = NULL;
    errno = 0;
    long value = strtol(text, &end, 10);
    if (errno != 0 || end == text || *end != '\0' || value < minimum || value > maximum) {
        return NO;
    }
    *out = value;
    return YES;
}

static BOOL B2OParseDouble(const char *text, double minimum, double maximum, double *out) {
    if (text == NULL || *text == '\0') {
        return NO;
    }
    char *end = NULL;
    errno = 0;
    double value = strtod(text, &end);
    if (errno != 0 || end == text || *end != '\0' || !isfinite(value) || value < minimum || value > maximum) {
        return NO;
    }
    *out = value;
    return YES;
}

// ---------------------------------------------------------------------------------------------
// ScreenCaptureKit (macOS 12.3+)
// ---------------------------------------------------------------------------------------------

API_AVAILABLE(macos(12.3))
static SCShareableContent *B2OFetchContent(BOOL onScreenOnly, NSError **outError) {
    __block SCShareableContent *result = nil;
    __block NSError *failure = nil;
    dispatch_semaphore_t done = dispatch_semaphore_create(0);
    [SCShareableContent getShareableContentExcludingDesktopWindows:YES
                                               onScreenWindowsOnly:onScreenOnly
                                                 completionHandler:^(SCShareableContent *content, NSError *error) {
                                                     result = content;
                                                     failure = error;
                                                     dispatch_semaphore_signal(done);
                                                 }];
    if (!B2OWait(done, 10.0)) {
        failure = [NSError errorWithDomain:@"b2o-screencap"
                                      code:-1
                                  userInfo:@{NSLocalizedDescriptionKey : @"Timed out listing windows and displays."}];
        result = nil;
    }
    if (outError != NULL) {
        *outError = failure;
    }
    return result;
}

API_AVAILABLE(macos(12.3))
static BOOL B2OIsPermissionError(NSError *error) {
    return error != nil && [error.domain isEqualToString:SCStreamErrorDomain] && error.code == SCStreamErrorUserDeclined;
}

static NSSet<NSString *> *B2OSkippedBundles(void) {
    static NSSet<NSString *> *skipped = nil;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        skipped = [NSSet setWithArray:@[
            @"com.apple.dock", @"com.apple.WindowManager", @"com.apple.controlcenter", @"com.apple.notificationcenterui",
            @"com.apple.Spotlight", @"com.apple.systemuiserver", @"com.apple.wallpaper.agent", @"com.apple.TextInputMenuAgent",
            @"com.apple.screencaptureui", @"com.apple.loginwindow"
        ]];
    });
    return skipped;
}

API_AVAILABLE(macos(12.3))
static BOOL B2OWindowIsUseful(SCWindow *window) {
    SCRunningApplication *app = window.owningApplication;
    if (app == nil || window.windowLayer != 0) {
        return NO;
    }
    CGSize size = window.frame.size;
    if (size.width < 120 || size.height < 80) {
        return NO;
    }
    NSString *bundle = app.bundleIdentifier ?: @"";
    if ([B2OSkippedBundles() containsObject:bundle]) {
        return NO;
    }
    // Never offer Browser2ONVIF's own windows (or this helper's parent process).
    if (app.processID == getpid() || app.processID == getppid() ||
        [app.applicationName isEqualToString:@"Browser2ONVIF"]) {
        return NO;
    }
    NSString *title = window.title ?: @"";
    if (title.length == 0 && (size.width < 300 || size.height < 200)) {
        return NO;  // untitled utility panels and invisible helper windows
    }
    return YES;
}

API_AVAILABLE(macos(12.3))
static NSDictionary *B2ODisplayInfo(SCDisplay *display, NSUInteger index) {
    long width = (long)display.width;
    long height = (long)display.height;
    long pixelWidth = width;
    long pixelHeight = height;
    CGDisplayModeRef mode = CGDisplayCopyDisplayMode(display.displayID);
    if (mode != NULL) {
        pixelWidth = (long)CGDisplayModeGetPixelWidth(mode);
        pixelHeight = (long)CGDisplayModeGetPixelHeight(mode);
        CGDisplayModeRelease(mode);
    }
    NSString *name = [NSString stringWithFormat:@"Display %lu (%ld\u00D7%ld)", (unsigned long)(index + 1), width, height];
    return @{
        @"id" : @(display.displayID),
        @"index" : @(index + 1),
        @"name" : name,
        @"model" : B2OScreenModelName(display.displayID) ?: @"",
        @"main" : @(display.displayID == CGMainDisplayID()),
        @"width" : @(width),
        @"height" : @(height),
        @"pixel_width" : @(pixelWidth),
        @"pixel_height" : @(pixelHeight),
    };
}

API_AVAILABLE(macos(12.3))
static NSArray<SCDisplay *> *B2OSortedDisplays(SCShareableContent *content) {
    // Main display first, then left-to-right, so "Display 1" matches what people expect.
    return [content.displays sortedArrayUsingComparator:^NSComparisonResult(SCDisplay *a, SCDisplay *b) {
        BOOL aMain = a.displayID == CGMainDisplayID();
        BOOL bMain = b.displayID == CGMainDisplayID();
        if (aMain != bMain) {
            return aMain ? NSOrderedAscending : NSOrderedDescending;
        }
        if (a.frame.origin.x != b.frame.origin.x) {
            return a.frame.origin.x < b.frame.origin.x ? NSOrderedAscending : NSOrderedDescending;
        }
        return a.displayID < b.displayID ? NSOrderedAscending : NSOrderedDescending;
    }];
}

API_AVAILABLE(macos(12.3))
static int B2OList(void) {
    NSError *error = nil;
    SCShareableContent *content = B2OFetchContent(YES, &error);
    if (content == nil) {
        BOOL denied = B2OIsPermissionError(error) || !CGPreflightScreenCaptureAccess();
        B2OPrintJSON(@{
            @"permission" : @(!denied),
            @"displays" : @[],
            @"windows" : @[],
            @"error" : error.localizedDescription ?: @"Could not list windows and displays.",
        });
        return denied ? B2OExitPermission : B2OExitFailed;
    }
    NSMutableArray *displays = [NSMutableArray array];
    NSArray<SCDisplay *> *sorted = B2OSortedDisplays(content);
    for (NSUInteger index = 0; index < sorted.count; index++) {
        [displays addObject:B2ODisplayInfo(sorted[index], index)];
    }
    NSMutableArray<NSDictionary *> *windows = [NSMutableArray array];
    for (SCWindow *window in content.windows) {
        if (!B2OWindowIsUseful(window)) {
            continue;
        }
        SCRunningApplication *app = window.owningApplication;
        [windows addObject:@{
            @"id" : @(window.windowID),
            @"app" : app.applicationName ?: @"",
            @"bundle_id" : app.bundleIdentifier ?: @"",
            @"title" : window.title ?: @"",
            @"width" : @((long)lround(window.frame.size.width)),
            @"height" : @((long)lround(window.frame.size.height)),
        }];
    }
    [windows sortUsingComparator:^NSComparisonResult(NSDictionary *a, NSDictionary *b) {
        NSComparisonResult byApp = [a[@"app"] localizedCaseInsensitiveCompare:b[@"app"]];
        return byApp != NSOrderedSame ? byApp : [a[@"title"] localizedCaseInsensitiveCompare:b[@"title"]];
    }];
    B2OPrintJSON(@{@"permission" : @YES, @"displays" : displays, @"windows" : windows});
    return B2OExitOK;
}

API_AVAILABLE(macos(12.3))
static BOOL B2OAppMatches(SCRunningApplication *app, NSString *wanted) {
    if (app == nil || wanted.length == 0) {
        return NO;
    }
    NSString *bundle = app.bundleIdentifier ?: @"";
    NSString *name = app.applicationName ?: @"";
    return [bundle caseInsensitiveCompare:wanted] == NSOrderedSame || [name caseInsensitiveCompare:wanted] == NSOrderedSame;
}

// Finds the window by id; if the id is gone (the app restarted), re-matches by app + title, then app alone.
API_AVAILABLE(macos(12.3))
static SCWindow *B2OFindWindow(SCShareableContent *content, CGWindowID windowID, NSString *app, NSString *title) {
    for (SCWindow *window in content.windows) {
        if (window.windowID == windowID) {
            return window;
        }
    }
    if (app.length == 0 && title.length == 0) {
        return nil;
    }
    for (int pass = 0; pass < 2; pass++) {
        BOOL useTitle = pass == 0 && title.length > 0;
        if (pass == 1 && app.length == 0) {
            break;
        }
        SCWindow *best = nil;
        double bestScore = -1;
        for (SCWindow *window in content.windows) {
            if (window.owningApplication == nil || window.windowLayer != 0) {
                continue;
            }
            if (app.length > 0 && !B2OAppMatches(window.owningApplication, app)) {
                continue;
            }
            if (useTitle && [window.title ?: @"" rangeOfString:title options:NSCaseInsensitiveSearch].location == NSNotFound) {
                continue;
            }
            if (!useTitle && pass == 0) {
                continue;  // no title to match on this pass
            }
            double score = window.frame.size.width * window.frame.size.height + (window.onScreen ? 1e9 : 0);
            if (score > bestScore) {
                best = window;
                bestScore = score;
            }
        }
        if (best != nil) {
            return best;
        }
    }
    return nil;
}

API_AVAILABLE(macos(12.3))
static SCDisplay *B2OFindDisplay(SCShareableContent *content, CGDirectDisplayID displayID) {
    for (SCDisplay *display in content.displays) {
        if (display.displayID == displayID) {
            return display;
        }
    }
    return nil;
}

API_AVAILABLE(macos(12.3))
@interface B2OCapturer : NSObject <SCStreamOutput, SCStreamDelegate>
@property(nonatomic, strong) SCStream *stream;
@property(nonatomic, strong) dispatch_queue_t frameQueue;
@property(nonatomic, strong) dispatch_source_t monitor;
@property(nonatomic) CGWindowID windowID;          // non-zero for window capture
@property(nonatomic) CGDirectDisplayID displayID;  // non-zero for display capture
@property(nonatomic) size_t maxWidth;
@property(nonatomic) size_t maxHeight;
@property(nonatomic) size_t outWidth;
@property(nonatomic) size_t outHeight;
@property(nonatomic) NSInteger fps;
@property(nonatomic) double quality;
@property(nonatomic) BOOL showsCursor;
@property(nonatomic) BOOL hiddenLogged;
@property(nonatomic) BOOL checking;
@property(nonatomic) uint64_t framesWritten;
@end

@implementation B2OCapturer

- (instancetype)init {
    self = [super init];
    if (self) {
        _frameQueue = dispatch_queue_create("b2o.screencap.frames", DISPATCH_QUEUE_SERIAL);
    }
    return self;
}

- (SCStreamConfiguration *)configurationWithWidth:(size_t)width height:(size_t)height {
    SCStreamConfiguration *configuration = [[SCStreamConfiguration alloc] init];
    configuration.width = width;
    configuration.height = height;
    configuration.minimumFrameInterval = CMTimeMake(1, (int32_t)self.fps);
    configuration.pixelFormat = kCVPixelFormatType_32BGRA;
    configuration.scalesToFit = YES;
    configuration.showsCursor = self.showsCursor;
    configuration.queueDepth = 4;  // small pool: low memory, frames are encoded right away
    return configuration;
}

- (int)startWithFilter:(SCContentFilter *)filter sourceSize:(CGSize)size {
    size_t width = 0;
    size_t height = 0;
    B2OFitSize(size.width, size.height, self.maxWidth, self.maxHeight, &width, &height);
    self.outWidth = width;
    self.outHeight = height;
    self.stream = [[SCStream alloc] initWithFilter:filter
                                     configuration:[self configurationWithWidth:width height:height]
                                          delegate:self];
    NSError *error = nil;
    if (![self.stream addStreamOutput:self type:SCStreamOutputTypeScreen sampleHandlerQueue:self.frameQueue error:&error]) {
        B2OLog(@"Could not attach to the capture stream: %@", error.localizedDescription);
        return B2OExitFailed;
    }
    __block NSError *startError = nil;
    dispatch_semaphore_t started = dispatch_semaphore_create(0);
    [self.stream startCaptureWithCompletionHandler:^(NSError *failure) {
        startError = failure;
        dispatch_semaphore_signal(started);
    }];
    if (!B2OWait(started, 10.0)) {
        B2OLog(@"Timed out starting capture.");
        return B2OExitFailed;
    }
    if (startError != nil) {
        B2OLog(@"Could not start capture: %@", startError.localizedDescription);
        return B2OIsPermissionError(startError) ? B2OExitPermission : B2OExitFailed;
    }
    B2OLog(@"Capturing %@ %u at %zux%zu, up to %ld fps.", self.windowID ? @"window" : @"display",
           self.windowID ? self.windowID : self.displayID, width, height, (long)self.fps);
    [self startMonitor];
    return B2OExitOK;
}

- (void)stopAndExit:(int)status {
    SCStream *stream = self.stream;
    if (stream != nil) {
        dispatch_semaphore_t stopped = dispatch_semaphore_create(0);
        [stream stopCaptureWithCompletionHandler:^(NSError *error) {
            dispatch_semaphore_signal(stopped);
        }];
        dispatch_semaphore_wait(stopped, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(NSEC_PER_SEC)));
    }
    exit(status);
}

// Every 2 seconds: notice a closed/minimized/resized window or an unplugged/re-moded display.
- (void)startMonitor {
    dispatch_queue_t queue = dispatch_get_global_queue(QOS_CLASS_UTILITY, 0);
    self.monitor = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, queue);
    dispatch_source_set_timer(self.monitor, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2 * NSEC_PER_SEC)),
                              (uint64_t)(2 * NSEC_PER_SEC), (uint64_t)(NSEC_PER_SEC / 2));
    __weak B2OCapturer *weakSelf = self;
    dispatch_source_set_event_handler(self.monitor, ^{
        [weakSelf checkSource];
    });
    dispatch_resume(self.monitor);
}

- (void)checkSource {
    if (getppid() == 1) {
        B2OLog(@"Browser2ONVIF is gone; stopping.");
        [self stopAndExit:B2OExitOK];
        return;
    }
    if (self.checking) {
        return;
    }
    self.checking = YES;
    BOOL wantWindow = self.windowID != 0;
    [SCShareableContent getShareableContentExcludingDesktopWindows:YES
                                               onScreenWindowsOnly:NO
                                                 completionHandler:^(SCShareableContent *content, NSError *error) {
                                                     dispatch_async(self.frameQueue, ^{
                                                         [self handleContent:content error:error window:wantWindow];
                                                     });
                                                 }];
}

- (void)handleContent:(SCShareableContent *)content error:(NSError *)error window:(BOOL)wantWindow {
    self.checking = NO;
    if (content == nil) {
        if (B2OIsPermissionError(error)) {
            B2OLog(@"Screen Recording permission was turned off.");
            [self stopAndExit:B2OExitPermission];
        }
        return;  // transient; try again next tick
    }
    CGSize size;
    if (wantWindow) {
        SCWindow *window = nil;
        for (SCWindow *candidate in content.windows) {
            if (candidate.windowID == self.windowID) {
                window = candidate;
                break;
            }
        }
        if (window == nil) {
            B2OLog(@"The window was closed.");
            [self stopAndExit:B2OExitNotFound];
            return;
        }
        if (!window.onScreen) {
            if (!self.hiddenLogged) {
                B2OLog(@"The window is minimized or hidden; holding the last frame.");
                self.hiddenLogged = YES;
            }
            return;
        }
        if (self.hiddenLogged) {
            B2OLog(@"The window is visible again.");
            self.hiddenLogged = NO;
        }
        size = window.frame.size;
    } else {
        SCDisplay *display = B2OFindDisplay(content, self.displayID);
        if (display == nil) {
            B2OLog(@"The display was disconnected.");
            [self stopAndExit:B2OExitNotFound];
            return;
        }
        size = CGSizeMake(display.width, display.height);
    }
    size_t width = 0;
    size_t height = 0;
    B2OFitSize(size.width, size.height, self.maxWidth, self.maxHeight, &width, &height);
    if (width == self.outWidth && height == self.outHeight) {
        return;
    }
    self.outWidth = width;
    self.outHeight = height;
    B2OLog(@"Source size changed; capturing at %zux%zu.", width, height);
    [self.stream updateConfiguration:[self configurationWithWidth:width height:height]
                   completionHandler:^(NSError *failure) {
                       if (failure != nil) {
                           B2OLog(@"Could not resize capture: %@", failure.localizedDescription);
                       }
                   }];
}

// SCStreamOutput
- (void)stream:(SCStream *)stream didOutputSampleBuffer:(CMSampleBufferRef)sampleBuffer ofType:(SCStreamOutputType)type {
    if (type != SCStreamOutputTypeScreen || !CMSampleBufferIsValid(sampleBuffer)) {
        return;
    }
    CFArrayRef attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, false);
    if (attachments != NULL && CFArrayGetCount(attachments) > 0) {
        NSDictionary *info = (__bridge NSDictionary *)(CFDictionaryRef)CFArrayGetValueAtIndex(attachments, 0);
        NSNumber *status = info[SCStreamFrameInfoStatus];
        // Idle frames mean "nothing changed"; Python keeps repeating the last frame for the encoder.
        if (status != nil && status.integerValue != SCFrameStatusComplete && status.integerValue != SCFrameStatusStarted) {
            return;
        }
    }
    CVImageBufferRef pixels = CMSampleBufferGetImageBuffer(sampleBuffer);
    if (pixels == NULL) {
        return;
    }
    @autoreleasepool {
        NSData *jpeg = B2OEncodeJPEG(pixels, self.quality);
        if (jpeg != nil) {
            B2OWriteFrame(jpeg);
            self.framesWritten += 1;
            if (self.framesWritten == 1) {
                B2OLog(@"First frame sent.");
            }
        }
    }
}

// SCStreamDelegate
- (void)stream:(SCStream *)stream didStopWithError:(NSError *)error {
    B2OLog(@"Capture stopped: %@", error.localizedDescription ?: @"unknown reason");
    int status = B2OIsPermissionError(error) ? B2OExitPermission : (self.windowID ? B2OExitNotFound : B2OExitFailed);
    exit(status);
}

@end

API_AVAILABLE(macos(12.3))
static int B2OCapture(BOOL wantWindow, long sourceID, NSString *app, NSString *title, long fps, long width, long height,
                      double quality, BOOL showsCursor) {
    if (!CGPreflightScreenCaptureAccess()) {
        B2OLog(@"Screen Recording permission is not granted to Browser2ONVIF.");
        return B2OExitPermission;
    }
    NSError *error = nil;
    SCShareableContent *content = B2OFetchContent(NO, &error);
    if (content == nil) {
        B2OLog(@"Could not list windows and displays: %@", error.localizedDescription);
        return B2OIsPermissionError(error) ? B2OExitPermission : B2OExitFailed;
    }
    B2OCapturer *capturer = [[B2OCapturer alloc] init];
    capturer.fps = fps;
    capturer.maxWidth = (size_t)width;
    capturer.maxHeight = (size_t)height;
    capturer.quality = quality;
    capturer.showsCursor = showsCursor;
    SCContentFilter *filter = nil;
    CGSize size = CGSizeZero;
    if (wantWindow) {
        SCWindow *window = B2OFindWindow(content, (CGWindowID)sourceID, app, title);
        if (window == nil) {
            B2OLog(@"Window %ld is not open%@.", sourceID, app.length ? [NSString stringWithFormat:@" and no %@ window matched", app] : @"");
            return B2OExitNotFound;
        }
        if (window.windowID != (CGWindowID)sourceID) {
            B2OLog(@"Window %ld is gone; matched %@ window %u instead.", sourceID,
                   window.owningApplication.applicationName ?: @"app", window.windowID);
            // Machine-readable hint for the engine (stderr only; stdout carries frames).
            fprintf(stderr, "B2O_MATCHED_WINDOW %u\n", window.windowID);
            fflush(stderr);
        }
        capturer.windowID = window.windowID;
        filter = [[SCContentFilter alloc] initWithDesktopIndependentWindow:window];
        size = window.frame.size;
    } else {
        SCDisplay *display = B2OFindDisplay(content, (CGDirectDisplayID)sourceID);
        if (display == nil) {
            B2OLog(@"Display %ld is not connected.", sourceID);
            return B2OExitNotFound;
        }
        capturer.displayID = display.displayID;
        filter = [[SCContentFilter alloc] initWithDisplay:display excludingWindows:@[]];
        size = CGSizeMake(display.width, display.height);
    }
    int status = [capturer startWithFilter:filter sourceSize:size];
    if (status != B2OExitOK) {
        return status;
    }

    // SIGTERM / SIGINT: stop the stream cleanly, then exit 0.
    static dispatch_source_t signalSources[2];
    int signals[2] = {SIGTERM, SIGINT};
    for (int index = 0; index < 2; index++) {
        signal(signals[index], SIG_IGN);
        signalSources[index] = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, (uintptr_t)signals[index], 0,
                                                      dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0));
        dispatch_source_set_event_handler(signalSources[index], ^{
            [capturer stopAndExit:B2OExitOK];
        });
        dispatch_resume(signalSources[index]);
    }
    CFRunLoopRun();
    return B2OExitOK;
}


// ---------------------------------------------------------------------------------------------
// Audio mode (Browser2ONVIF "Include audio"): one camera's Chrome only, raw float32 PCM on stdout.
//
//   b2o-screencap --capture-audio-pid <chrome pid> [--sample-rate 48000] [--channels 2] [--exit-on-stdin-eof]
//
// Captures the audio of the given process and every process under it (Chrome plays sound from a helper
// process), re-checked every 2 seconds. Output: interleaved little-endian float32 at the requested rate,
// silence while the page is quiet so the stream never stalls. Needs macOS 13 and Screen Recording.
// ---------------------------------------------------------------------------------------------

static pid_t B2OParentPID(pid_t pid) {
    struct proc_bsdinfo info;
    int size = proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, (int)sizeof(info));
    return size == (int)sizeof(info) ? (pid_t)info.pbi_ppid : 0;
}

static BOOL B2OUnderPID(pid_t pid, pid_t root) {
    for (int depth = 0; depth < 32 && pid > 1; depth++) {
        if (pid == root) {
            return YES;
        }
        pid = B2OParentPID(pid);
    }
    return NO;
}

API_AVAILABLE(macos(13.0))
@interface B2OAudioCapturer : NSObject <SCStreamOutput, SCStreamDelegate>
@property(nonatomic, strong) SCStream *stream;
@property(nonatomic, strong) dispatch_queue_t audioQueue;
@property(nonatomic, strong) dispatch_source_t monitor;
@property(nonatomic, strong) dispatch_source_t filler;
@property(nonatomic, strong) NSSet<NSNumber *> *pids;
@property(nonatomic) pid_t rootPID;
@property(nonatomic) long sampleRate;
@property(nonatomic) long channels;
@property(nonatomic) CFAbsoluteTime lastAudio;
@property(nonatomic) BOOL checking;
@property(nonatomic) BOOL announced;
@end

@implementation B2OAudioCapturer

- (instancetype)init {
    self = [super init];
    if (self) {
        _audioQueue = dispatch_queue_create("b2o.screencap.audio", DISPATCH_QUEUE_SERIAL);
    }
    return self;
}

- (NSArray<SCRunningApplication *> *)appsIn:(SCShareableContent *)content pids:(NSSet<NSNumber *> **)outPIDs {
    NSMutableArray<SCRunningApplication *> *apps = [NSMutableArray array];
    NSMutableSet<NSNumber *> *pids = [NSMutableSet set];
    for (SCRunningApplication *app in content.applications) {
        if (B2OUnderPID(app.processID, self.rootPID)) {
            [apps addObject:app];
            [pids addObject:@(app.processID)];
        }
    }
    if (outPIDs != NULL) {
        *outPIDs = pids;
    }
    return apps;
}

- (SCStreamConfiguration *)configuration {
    SCStreamConfiguration *configuration = [[SCStreamConfiguration alloc] init];
    configuration.width = 2;   // video is required by the API but unused: smallest, slowest possible
    configuration.height = 2;
    configuration.minimumFrameInterval = CMTimeMake(1, 1);
    configuration.showsCursor = NO;
    configuration.capturesAudio = YES;
    configuration.excludesCurrentProcessAudio = YES;
    configuration.sampleRate = (NSInteger)self.sampleRate;
    configuration.channelCount = (NSInteger)self.channels;
    return configuration;
}

- (int)startWithContent:(SCShareableContent *)content {
    NSSet<NSNumber *> *pids = nil;
    NSArray<SCRunningApplication *> *apps = [self appsIn:content pids:&pids];
    SCDisplay *display = content.displays.firstObject;
    if (apps.count == 0 || display == nil) {
        B2OLog(@"Chrome process %d is not available for audio capture.", self.rootPID);
        return B2OExitNotFound;
    }
    self.pids = pids;
    SCContentFilter *filter = [[SCContentFilter alloc] initWithDisplay:display includingApplications:apps exceptingWindows:@[]];
    self.stream = [[SCStream alloc] initWithFilter:filter configuration:[self configuration] delegate:self];
    NSError *error = nil;
    if (![self.stream addStreamOutput:self type:SCStreamOutputTypeAudio sampleHandlerQueue:self.audioQueue error:&error]) {
        B2OLog(@"Could not attach to the audio stream: %@", error.localizedDescription);
        return B2OExitFailed;
    }
    __block NSError *startError = nil;
    dispatch_semaphore_t started = dispatch_semaphore_create(0);
    [self.stream startCaptureWithCompletionHandler:^(NSError *failure) {
        startError = failure;
        dispatch_semaphore_signal(started);
    }];
    if (!B2OWait(started, 10.0)) {
        B2OLog(@"Timed out starting audio capture.");
        return B2OExitFailed;
    }
    if (startError != nil) {
        B2OLog(@"Could not start audio capture: %@", startError.localizedDescription);
        return B2OIsPermissionError(startError) ? B2OExitPermission : B2OExitFailed;
    }
    B2OLog(@"Capturing audio of Chrome %d (%lu processes) at %ld Hz, %ld ch.", self.rootPID,
           (unsigned long)pids.count, self.sampleRate, self.channels);
    self.lastAudio = CFAbsoluteTimeGetCurrent();
    [self startTimers];
    return B2OExitOK;
}

- (void)startTimers {
    dispatch_queue_t utility = dispatch_get_global_queue(QOS_CLASS_UTILITY, 0);
    self.monitor = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, utility);
    dispatch_source_set_timer(self.monitor, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2 * NSEC_PER_SEC)),
                              (uint64_t)(2 * NSEC_PER_SEC), (uint64_t)(NSEC_PER_SEC / 2));
    __weak B2OAudioCapturer *weakSelf = self;
    dispatch_source_set_event_handler(self.monitor, ^{
        [weakSelf checkProcesses];
    });
    dispatch_resume(self.monitor);
    // Silence filler: a quiet page delivers no samples; keep a steady 20 ms of silence flowing instead.
    self.filler = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, self.audioQueue);
    dispatch_source_set_timer(self.filler, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(NSEC_PER_SEC / 50)),
                              (uint64_t)(NSEC_PER_SEC / 50), (uint64_t)(NSEC_PER_SEC / 500));
    dispatch_source_set_event_handler(self.filler, ^{
        [weakSelf fillSilence];
    });
    dispatch_resume(self.filler);
}

- (void)fillSilence {
    if (CFAbsoluteTimeGetCurrent() - self.lastAudio < 0.2) {
        return;
    }
    size_t frames = (size_t)(self.sampleRate / 50);
    size_t bytes = frames * (size_t)self.channels * sizeof(float);
    float *zeros = calloc(1, bytes);
    if (zeros == NULL) {
        return;
    }
    struct iovec part = {zeros, bytes};
    B2OWriteAll(&part, 1);
    free(zeros);
}

- (void)checkProcesses {
    if (getppid() == 1) {
        B2OLog(@"Browser2ONVIF is gone; stopping audio.");
        exit(B2OExitOK);
    }
    if (self.checking) {
        return;
    }
    self.checking = YES;
    [SCShareableContent getShareableContentExcludingDesktopWindows:YES
                                               onScreenWindowsOnly:NO
                                                 completionHandler:^(SCShareableContent *content, NSError *error) {
        dispatch_async(self.audioQueue, ^{
            [self refreshWith:content error:error];
        });
    }];
}

- (void)refreshWith:(SCShareableContent *)content error:(NSError *)error {
    self.checking = NO;
    if (content == nil) {
        if (B2OIsPermissionError(error)) {
            B2OLog(@"Screen Recording permission was turned off.");
            exit(B2OExitPermission);
        }
        return;
    }
    if (kill(self.rootPID, 0) != 0 && errno == ESRCH) {
        B2OLog(@"Chrome %d quit; stopping audio.", self.rootPID);
        exit(B2OExitNotFound);
    }
    NSSet<NSNumber *> *pids = nil;
    NSArray<SCRunningApplication *> *apps = [self appsIn:content pids:&pids];
    SCDisplay *display = content.displays.firstObject;
    if (apps.count == 0 || display == nil || [pids isEqualToSet:self.pids]) {
        return;
    }
    self.pids = pids;
    SCContentFilter *filter = [[SCContentFilter alloc] initWithDisplay:display includingApplications:apps exceptingWindows:@[]];
    [self.stream updateContentFilter:filter completionHandler:^(NSError *failure) {
        if (failure != nil) {
            B2OLog(@"Could not follow Chrome's audio process: %@", failure.localizedDescription);
        }
    }];
}

// SCStreamOutput: interleave whatever ScreenCaptureKit hands us (normally non-interleaved float32).
- (void)stream:(SCStream *)stream didOutputSampleBuffer:(CMSampleBufferRef)sampleBuffer ofType:(SCStreamOutputType)type {
    if (type != SCStreamOutputTypeAudio || !CMSampleBufferIsValid(sampleBuffer)) {
        return;
    }
    CMFormatDescriptionRef format = CMSampleBufferGetFormatDescription(sampleBuffer);
    const AudioStreamBasicDescription *asbd = format ? CMAudioFormatDescriptionGetStreamBasicDescription(format) : NULL;
    if (asbd == NULL || !(asbd->mFormatFlags & kAudioFormatFlagIsFloat) || asbd->mBitsPerChannel != 32) {
        return;
    }
    CMItemCount frames = CMSampleBufferGetNumSamples(sampleBuffer);
    if (frames <= 0) {
        return;
    }
    size_t listSize = 0;
    CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(sampleBuffer, &listSize, NULL, 0, NULL, NULL, 0, NULL);
    if (listSize == 0) {
        return;
    }
    AudioBufferList *list = malloc(listSize);
    if (list == NULL) {
        return;
    }
    CMBlockBufferRef block = NULL;
    OSStatus status = CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(
        sampleBuffer, NULL, list, listSize, NULL, NULL, kCMSampleBufferFlag_AudioBufferList_Assure16ByteAlignment, &block);
    if (status == noErr) {
        BOOL planar = (asbd->mFormatFlags & kAudioFormatFlagIsNonInterleaved) != 0;
        UInt32 sourceChannels = planar ? list->mNumberBuffers : asbd->mChannelsPerFrame;
        size_t outChannels = (size_t)self.channels;
        size_t bytes = (size_t)frames * outChannels * sizeof(float);
        float *out = malloc(bytes);
        if (out != NULL && sourceChannels > 0) {
            for (CMItemCount frame = 0; frame < frames; frame++) {
                for (size_t channel = 0; channel < outChannels; channel++) {
                    UInt32 from = channel < sourceChannels ? (UInt32)channel : sourceChannels - 1;
                    float value = 0;
                    if (planar) {
                        const float *data = list->mBuffers[from].mData;
                        if (data != NULL && (size_t)frame * sizeof(float) < list->mBuffers[from].mDataByteSize) {
                            value = data[frame];
                        }
                    } else {
                        const float *data = list->mBuffers[0].mData;
                        size_t at = (size_t)frame * sourceChannels + from;
                        if (data != NULL && at * sizeof(float) < list->mBuffers[0].mDataByteSize) {
                            value = data[at];
                        }
                    }
                    out[(size_t)frame * outChannels + channel] = value;
                }
            }
            self.lastAudio = CFAbsoluteTimeGetCurrent();
            struct iovec part = {out, bytes};
            B2OWriteAll(&part, 1);
            if (!self.announced) {
                self.announced = YES;
                B2OLog(@"First audio sent.");
            }
        }
        free(out);
    }
    if (block != NULL) {
        CFRelease(block);
    }
    free(list);
}

- (void)stream:(SCStream *)stream didStopWithError:(NSError *)error {
    B2OLog(@"Audio capture stopped: %@", error.localizedDescription ?: @"unknown reason");
    exit(B2OIsPermissionError(error) ? B2OExitPermission : B2OExitFailed);
}

@end

API_AVAILABLE(macos(13.0))
static int B2OCaptureAudio(long pid, long sampleRate, long channels) {
    if (!CGPreflightScreenCaptureAccess()) {
        B2OLog(@"Screen Recording permission is not granted to Browser2ONVIF.");
        return B2OExitPermission;
    }
    NSError *error = nil;
    SCShareableContent *content = B2OFetchContent(NO, &error);
    if (content == nil) {
        B2OLog(@"Could not list apps: %@", error.localizedDescription);
        return B2OIsPermissionError(error) ? B2OExitPermission : B2OExitFailed;
    }
    static B2OAudioCapturer *capturer;
    capturer = [[B2OAudioCapturer alloc] init];
    capturer.rootPID = (pid_t)pid;
    capturer.sampleRate = sampleRate;
    capturer.channels = channels;
    int status = [capturer startWithContent:content];
    if (status != B2OExitOK) {
        return status;
    }
    static dispatch_source_t signalSources[2];
    int signals[2] = {SIGTERM, SIGINT};
    for (int index = 0; index < 2; index++) {
        signal(signals[index], SIG_IGN);
        signalSources[index] = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, (uintptr_t)signals[index], 0,
                                                      dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0));
        dispatch_source_set_event_handler(signalSources[index], ^{
            exit(B2OExitOK);
        });
        dispatch_resume(signalSources[index]);
    }
    CFRunLoopRun();
    return B2OExitOK;
}

// Quits when the parent closes our stdin, so a crashed engine never leaves a capture running.
static void B2OWatchStdin(void) {
    static dispatch_source_t source;
    source = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, STDIN_FILENO, 0,
                                    dispatch_get_global_queue(QOS_CLASS_UTILITY, 0));
    dispatch_source_set_event_handler(source, ^{
        char buffer[256];
        ssize_t count = read(STDIN_FILENO, buffer, sizeof(buffer));
        if (count == 0 || (count < 0 && errno != EAGAIN && errno != EINTR)) {
            B2OLog(@"Parent closed the control pipe; stopping.");
            exit(B2OExitOK);
        }
    });
    dispatch_resume(source);
}

static void B2OUsage(void) {
    fputs("usage: b2o-screencap --check-permission | --request-permission | --list\n"
          "       b2o-screencap --capture-display <id> [options]\n"
          "       b2o-screencap --capture-window <id> [--app <bundle id or name>] [--title <text>] [options]\n"
          "       b2o-screencap --capture-audio-pid <pid> [--sample-rate <8000-48000>] [--channels <1-2>]\n"
          "options: --fps <5-30> --width <W> --height <H> --quality <0.1-1.0> --no-cursor --exit-on-stdin-eof\n",
          stderr);
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        signal(SIGPIPE, SIG_IGN);
        if (argc < 2) {
            B2OUsage();
            return B2OExitUsage;
        }
        const char *command = argv[1];
        if (strcmp(command, "--help") == 0 || strcmp(command, "-h") == 0) {
            B2OUsage();
            return B2OExitOK;
        }
        if (strcmp(command, "--check-permission") == 0) {
            B2OPrintJSON(@{@"granted" : @(CGPreflightScreenCaptureAccess())});
            return B2OExitOK;
        }
        if (strcmp(command, "--request-permission") == 0) {
            BOOL granted = CGPreflightScreenCaptureAccess() || CGRequestScreenCaptureAccess();
            B2OPrintJSON(@{@"granted" : @(granted)});
            return B2OExitOK;
        }

        if (strcmp(command, "--capture-audio-pid") == 0) {
            long pid = 0;
            long sampleRate = 48000;
            long channels = 2;
            BOOL watch = NO;
            if (argc < 3 || !B2OParseLong(argv[2], 2, 99999999, &pid)) {
                B2OLog(@"--capture-audio-pid needs a process id.");
                return B2OExitUsage;
            }
            for (int at = 3; at < argc; at++) {
                const char *option = argv[at];
                const char *value = at + 1 < argc ? argv[at + 1] : NULL;
                BOOL ok = YES;
                if (strcmp(option, "--sample-rate") == 0) {
                    ok = B2OParseLong(value, 8000, 48000, &sampleRate);
                    at++;
                } else if (strcmp(option, "--channels") == 0) {
                    ok = B2OParseLong(value, 1, 2, &channels);
                    at++;
                } else if (strcmp(option, "--exit-on-stdin-eof") == 0) {
                    watch = YES;
                } else {
                    ok = NO;
                }
                if (!ok) {
                    B2OLog(@"Bad or missing value for %s.", option);
                    B2OUsage();
                    return B2OExitUsage;
                }
            }
            if (@available(macOS 13.0, *)) {
                [NSApplication sharedApplication];
                [NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
                if (watch) {
                    B2OWatchStdin();
                }
                return B2OCaptureAudio(pid, sampleRate, channels);
            }
            B2OLog(@"Camera audio needs macOS 13 or later.");
            return B2OExitUnsupported;
        }

        BOOL list = strcmp(command, "--list") == 0;
        BOOL wantWindow = strcmp(command, "--capture-window") == 0;
        BOOL wantDisplay = strcmp(command, "--capture-display") == 0;
        if (!list && !wantWindow && !wantDisplay) {
            B2OUsage();
            return B2OExitUsage;
        }

        long sourceID = 0;
        long fps = 15;
        long width = 1280;
        long height = 720;
        double quality = 0.75;
        BOOL showsCursor = YES;
        BOOL watchStdin = NO;
        NSString *app = @"";
        NSString *title = @"";
        int index = 2;
        if (!list) {
            if (argc < 3 || !B2OParseLong(argv[2], 1, (long)UINT32_MAX, &sourceID)) {
                B2OLog(@"%s needs a numeric id.", command);
                return B2OExitUsage;
            }
            index = 3;
        }
        for (; index < argc; index++) {
            const char *option = argv[index];
            const char *value = index + 1 < argc ? argv[index + 1] : NULL;
            BOOL ok = YES;
            if (strcmp(option, "--fps") == 0) {
                ok = B2OParseLong(value, 5, 30, &fps);
                index++;
            } else if (strcmp(option, "--width") == 0) {
                ok = B2OParseLong(value, 160, 7680, &width);
                index++;
            } else if (strcmp(option, "--height") == 0) {
                ok = B2OParseLong(value, 90, 4320, &height);
                index++;
            } else if (strcmp(option, "--quality") == 0) {
                ok = B2OParseDouble(value, 0.1, 1.0, &quality);
                index++;
            } else if (strcmp(option, "--app") == 0) {
                ok = value != NULL;
                app = value ? ([NSString stringWithUTF8String:value] ?: @"") : @"";
                index++;
            } else if (strcmp(option, "--title") == 0) {
                ok = value != NULL;
                title = value ? ([NSString stringWithUTF8String:value] ?: @"") : @"";
                index++;
            } else if (strcmp(option, "--no-cursor") == 0) {
                showsCursor = NO;
            } else if (strcmp(option, "--exit-on-stdin-eof") == 0) {
                watchStdin = YES;
            } else {
                ok = NO;
            }
            if (!ok) {
                B2OLog(@"Bad or missing value for %s.", option);
                B2OUsage();
                return B2OExitUsage;
            }
        }

        if (@available(macOS 12.3, *)) {
            // A faceless app object: lets ScreenCaptureKit and NSScreen talk to the window server
            // without ever showing a Dock icon or menu bar.
            [NSApplication sharedApplication];
            [NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
            if (list) {
                return B2OList();
            }
            if (watchStdin) {
                B2OWatchStdin();
            }
            return B2OCapture(wantWindow, sourceID, app, title, fps, width, height, quality, showsCursor);
        } else {
            B2OLog(@"Mac window and display cameras need macOS 12.3 or later.");
            if (list) {
                B2OPrintJSON(@{@"permission" : @NO, @"displays" : @[], @"windows" : @[],
                               @"error" : @"Mac window and display cameras need macOS 12.3 or later."});
            }
            return B2OExitUnsupported;
        }
    }
}
