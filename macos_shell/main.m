// Browser2ONVIF native shell: AppKit window + WKWebView + menu bar item (Objective-C, ARC).
// Starts ui_server.py, reads its {"port","token"} handshake line, and shows the web UI.
// Build: clang -fobjc-arc -O2 -mmacosx-version-min=12.0 -framework Cocoa -framework WebKit \
//          macos_shell/main.m -o Browser2ONVIF
// Port of the earlier main.swift (same behavior); Objective-C avoids Swift toolchain / SDK mismatches.

#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>
#include <signal.h>

static NSString *const kThemeDefaultsKey = @"b2o_theme";   // "system" | "dark" | "light"
static NSString *const kLogHint = @"See ~/Library/Logs/Browser2ONVIF/browser2onvif.log";

static NSString *B2OSanitizedTheme(NSString *mode) {
    if ([mode isEqualToString:@"dark"] || [mode isEqualToString:@"light"]) {
        return mode;
    }
    return @"system";
}

#pragma mark - Window placement memory
// Saved to ~/Library/Application Support/Browser2ONVIF/window_state.json (a plain file: it survives the re-signing of
// ad-hoc alpha updates, which NSUserDefaults / frame autosave do not reliably do, and matches the Windows app).
// Shape: {"version":1,"main":{x,y,width,height,maximized,fullscreen},"tk":{...}}; x,y are Cocoa screen coordinates
// (bottom-left origin) and the rect is the window's NORMAL frame (not zoomed / full screen). Rules mirror window_state.py.
// Helpers drafted on aiserver (qwen2.5-coder:14b), then reviewed and corrected.
static const NSUInteger kWindowStateMaxBytes = 8192;
static const CGFloat kMinVisibleW = 100, kMinVisibleH = 80;

// The window_state.json path.
static NSString *B2OWindowStatePath(void) {
    NSString *base = [NSSearchPathForDirectoriesInDomains(NSApplicationSupportDirectory, NSUserDomainMask, YES) firstObject];
    return [[base stringByAppendingPathComponent:@"Browser2ONVIF"] stringByAppendingPathComponent:@"window_state.json"];
}

// Work areas (visibleFrame) of every connected screen as NSValue rects; the primary screen (menu bar) first.
static NSArray<NSValue *> *B2OMonitorFrames(void) {
    NSMutableArray<NSValue *> *frames = [NSMutableArray array];
    for (NSScreen *screen in [NSScreen screens]) {
        [frames addObject:[NSValue valueWithRect:screen.visibleFrame]];
    }
    return frames;
}

static NSSize B2OFitSize(NSSize size, NSRect monitor, NSSize minSize) {
    return NSMakeSize(MAX(MIN(size.width, NSWidth(monitor)), minSize.width), MAX(MIN(size.height, NSHeight(monitor)), minSize.height));
}

static NSRect B2OCentered(NSRect monitor, NSSize size) {
    return NSMakeRect(NSMidX(monitor) - size.width / 2, NSMidY(monitor) - size.height / 2, size.width, size.height);
}

// A saved frame made safe for the screens connected now: on-screen windows keep their exact position (size limited to
// minSize...screen size); one with less than 100x80 px showing on every screen (e.g. its monitor was unplugged) is centered
// on the primary screen. The title bar can never end up above the top of the screen's work area.
static NSRect B2OClampFrame(NSRect saved, BOOL savedValid, NSArray<NSValue *> *monitors, NSSize minSize, NSSize defaultSize) {
    if (monitors.count == 0) {
        return savedValid ? saved : NSMakeRect(0, 0, defaultSize.width, defaultSize.height);
    }
    NSRect primary = monitors[0].rectValue;
    if (!savedValid) {
        return B2OCentered(primary, B2OFitSize(defaultSize, primary, minSize));
    }
    NSRect best = NSZeroRect;
    CGFloat bestArea = 0;
    for (NSValue *value in monitors) {
        NSRect overlap = NSIntersectionRect(saved, value.rectValue);
        CGFloat area = NSWidth(overlap) * NSHeight(overlap);
        if (NSWidth(overlap) >= kMinVisibleW && NSHeight(overlap) >= kMinVisibleH && area > bestArea) {
            best = value.rectValue;
            bestArea = area;
        }
    }
    if (bestArea == 0) {
        return B2OCentered(primary, B2OFitSize(saved.size, primary, minSize));
    }
    NSSize size = B2OFitSize(saved.size, best, minSize);
    CGFloat x = MIN(MAX(saved.origin.x, NSMinX(best) - size.width + kMinVisibleW), NSMaxX(best) - kMinVisibleW);
    CGFloat y = MAX(MIN(saved.origin.y, NSMaxY(best) - size.height), NSMinY(best) - size.height + kMinVisibleH);
    if (!NSEqualSizes(size, saved.size)) {   // shrunk to fit: pull it fully onto the screen as well
        x = MAX(MIN(x, NSMaxX(best) - size.width), NSMinX(best));
        y = MAX(MIN(y, NSMaxY(best) - size.height), NSMinY(best));
    }
    return NSMakeRect(x, y, size.width, size.height);
}

static BOOL B2OReasonableNumber(id value) {
    return [value isKindOfClass:[NSNumber class]] && isfinite([value doubleValue]) && fabs([value doubleValue]) <= 100000;
}

// Reads the saved main-window state. NO (never a crash) when the file is missing, oversized, corrupt or invalid.
static BOOL B2OLoadWindowState(NSRect *frame, BOOL *zoomed, BOOL *fullscreen) {
    NSData *data = [NSData dataWithContentsOfFile:B2OWindowStatePath()];
    if (data == nil || data.length > kWindowStateMaxBytes) {
        return NO;
    }
    id json = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
    if (![json isKindOfClass:[NSDictionary class]] || [json[@"version"] integerValue] != 1) {
        return NO;
    }
    NSDictionary *main = json[@"main"];
    if (![main isKindOfClass:[NSDictionary class]]) {
        return NO;
    }
    for (NSString *key in @[ @"x", @"y", @"width", @"height" ]) {
        if (!B2OReasonableNumber(main[key])) {
            return NO;
        }
    }
    if ([main[@"width"] doubleValue] <= 0 || [main[@"height"] doubleValue] <= 0) {
        return NO;
    }
    *frame = NSMakeRect([main[@"x"] doubleValue], [main[@"y"] doubleValue], [main[@"width"] doubleValue], [main[@"height"] doubleValue]);
    *zoomed = [main[@"maximized"] isKindOfClass:[NSNumber class]] && [main[@"maximized"] boolValue];
    *fullscreen = [main[@"fullscreen"] isKindOfClass:[NSNumber class]] && [main[@"fullscreen"] boolValue];
    return YES;
}

// Writes the main-window state (atomic, 0600), keeping the other sections of the file. Errors are ignored.
static void B2OSaveWindowState(NSRect frame, BOOL zoomed, BOOL fullscreen) {
    NSString *path = B2OWindowStatePath();
    NSMutableDictionary *json = [NSMutableDictionary dictionary];
    NSData *existing = [NSData dataWithContentsOfFile:path];
    if (existing != nil && existing.length <= kWindowStateMaxBytes) {
        id old = [NSJSONSerialization JSONObjectWithData:existing options:NSJSONReadingMutableContainers error:nil];
        if ([old isKindOfClass:[NSDictionary class]] && [old[@"version"] integerValue] == 1) {
            [json addEntriesFromDictionary:old];
        }
    }
    json[@"version"] = @1;
    json[@"main"] = @{
        @"x": @((NSInteger)lround(frame.origin.x)), @"y": @((NSInteger)lround(frame.origin.y)),
        @"width": @((NSInteger)lround(frame.size.width)), @"height": @((NSInteger)lround(frame.size.height)),
        @"maximized": @(zoomed), @"fullscreen": @(fullscreen)
    };
    NSData *out = [NSJSONSerialization dataWithJSONObject:json options:NSJSONWritingSortedKeys error:nil];
    if (out == nil) {
        return;
    }
    NSFileManager *fm = [NSFileManager defaultManager];
    [fm createDirectoryAtPath:[path stringByDeletingLastPathComponent] withIntermediateDirectories:YES
                   attributes:@{ NSFilePosixPermissions: @0700 } error:nil];
    if ([out writeToFile:path options:NSDataWritingAtomic error:nil]) {
        [fm setAttributes:@{ NSFilePosixPermissions: @0600 } ofItemAtPath:path error:nil];
    }
}

@interface AppDelegate : NSObject <NSApplicationDelegate, NSWindowDelegate, WKUIDelegate, WKNavigationDelegate, WKScriptMessageHandler>
@property (nonatomic, strong) NSWindow *window;
@property (nonatomic, strong) WKWebView *webView;
@property (nonatomic, strong) NSStatusItem *statusItem;
@property (nonatomic, strong) NSTask *python;
@property (nonatomic, strong) NSTimer *handshakeTimer;
@property (nonatomic, assign) NSInteger port;
@property (nonatomic, copy) NSString *token;
@property (atomic, assign) BOOL handshakeDone;   // read from the pipe's background queue
@property (atomic, assign) BOOL quitting;
@property (nonatomic, assign) NSRect normalFrame;          // last un-zoomed, non-full-screen frame (what is saved)
@property (nonatomic, assign) BOOL hasNormalFrame;
@property (nonatomic, assign) BOOL restoreZoomed;          // saved state to re-apply once, after the first show
@property (nonatomic, assign) BOOL restoreFullscreen;
@property (nonatomic, strong) NSDate *ignoreFramesUntil;   // zoom / full-screen animations pass through odd frames
@property (nonatomic, strong) NSTimer *stateSaveTimer;
@end

@implementation AppDelegate

#pragma mark - Launch

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    self.token = @"";
    [self applyAppearance:[self savedTheme]];
    [self buildMainMenu];
    [self buildStatusItem];
    [self startServer];
}

- (NSString *)savedTheme {
    return B2OSanitizedTheme([[NSUserDefaults standardUserDefaults] stringForKey:kThemeDefaultsKey]);
}

- (void)startServer {
    NSArray<NSString *> *candidates = @[
        @"/opt/homebrew/opt/python@3.13/Frameworks/Python.framework/Versions/3.13/Resources/Python.app/Contents/MacOS/Python",
        @"/opt/homebrew/bin/python3.13",
        @"/usr/bin/python3",
    ];
    NSString *pythonPath = nil;
    NSFileManager *fm = [NSFileManager defaultManager];
    for (NSString *candidate in candidates) {
        if ([fm isExecutableFileAtPath:candidate]) {
            pythonPath = candidate;
            break;
        }
    }
    if (pythonPath == nil) {
        [self failWithMessage:@"Browser2ONVIF needs Homebrew Python 3.13."
                       detail:@"Install it with: brew install python@3.13"];
        return;
    }
    NSString *resources = [[NSBundle mainBundle] resourcePath];
    if (resources == nil) {
        [self failWithMessage:@"The app bundle is missing its Resources folder." detail:@""];
        return;
    }
    NSString *script = [resources stringByAppendingPathComponent:@"ui_server.py"];

    NSTask *task = [[NSTask alloc] init];
    task.executableURL = [NSURL fileURLWithPath:pythonPath];
    // -I: isolated mode (ignores PYTHON* variables, user site-packages and the current directory).
    // --exit-with-parent: the engine cleans up and quits if this shell dies without a clean Quit.
    task.arguments = @[ @"-I", @"-u", script, @"--exit-with-parent" ];
    task.currentDirectoryURL = [NSURL fileURLWithPath:resources isDirectory:YES];
    // Nothing from the user's shell environment may redirect the interpreter or inject libraries.
    NSMutableDictionary<NSString *, NSString *> *env = [[[NSProcessInfo processInfo] environment] mutableCopy];
    for (NSString *key in [env allKeys]) {
        if ([key hasPrefix:@"PYTHON"] || [key hasPrefix:@"DYLD_"] || [key hasPrefix:@"LD_"] ||
            [key isEqualToString:@"SSLKEYLOGFILE"]) {
            [env removeObjectForKey:key];
        }
    }
    task.environment = env;

    NSPipe *outPipe = [NSPipe pipe];
    NSPipe *errPipe = [NSPipe pipe];
    task.standardOutput = outPipe;
    task.standardError = errPipe;

    __weak AppDelegate *weakSelf = self;
    NSMutableData *buffer = [NSMutableData data];   // only touched on the handler's serial queue
    outPipe.fileHandleForReading.readabilityHandler = ^(NSFileHandle *handle) {
        NSData *chunk = [handle availableData];
        if (chunk.length == 0) {
            handle.readabilityHandler = nil;
            return;
        }
        [buffer appendData:chunk];
        while (YES) {
            NSRange newline = [buffer rangeOfData:[NSData dataWithBytes:"\n" length:1]
                                          options:0
                                            range:NSMakeRange(0, buffer.length)];
            if (newline.location == NSNotFound) {
                break;
            }
            NSData *lineData = [buffer subdataWithRange:NSMakeRange(0, newline.location)];
            [buffer replaceBytesInRange:NSMakeRange(0, newline.location + 1) withBytes:NULL length:0];
            NSString *line = [[NSString alloc] initWithData:lineData encoding:NSUTF8StringEncoding];
            if (line != nil) {
                [weakSelf handleServerLine:line];
            }
        }
    };
    errPipe.fileHandleForReading.readabilityHandler = ^(NSFileHandle *handle) {
        NSData *chunk = [handle availableData];
        if (chunk.length == 0) {
            handle.readabilityHandler = nil;
            return;
        }
        NSString *text = [[NSString alloc] initWithData:chunk encoding:NSUTF8StringEncoding];
        if (text != nil) {
            NSString *trimmed = [text stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
            if (trimmed.length > 300) {
                trimmed = [trimmed substringToIndex:300];   // keep paths and tracebacks out of the system log
            }
            NSLog(@"ui_server: %@", trimmed);
        }
    };
    task.terminationHandler = ^(NSTask *finished) {
        int status = finished.terminationStatus;
        dispatch_async(dispatch_get_main_queue(), ^{
            AppDelegate *strongSelf = weakSelf;
            if (strongSelf == nil || strongSelf.quitting) {
                return;
            }
            NSString *message = [NSString stringWithFormat:
                @"The Browser2ONVIF engine stopped unexpectedly (exit %d).", status];
            [strongSelf failWithMessage:message detail:kLogHint];
        });
    };

    NSError *launchError = nil;
    if (![task launchAndReturnError:&launchError]) {
        [self failWithMessage:@"Could not start the Browser2ONVIF engine."
                       detail:(launchError.localizedDescription ?: @"")];
        return;
    }
    self.python = task;
    self.handshakeTimer = [NSTimer scheduledTimerWithTimeInterval:20.0 repeats:NO block:^(NSTimer *timer) {
        AppDelegate *strongSelf = weakSelf;
        if (strongSelf == nil || strongSelf.handshakeDone) {
            return;
        }
        [strongSelf failWithMessage:@"The Browser2ONVIF engine did not start within 20 seconds." detail:kLogHint];
    }];
}

// Runs on the stdout pipe's background queue.
- (void)handleServerLine:(NSString *)line {
    NSString *trimmed = [line stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceCharacterSet]];
    NSNumber *portValue = nil;
    NSString *tokenValue = nil;
    if (!self.handshakeDone && [trimmed hasPrefix:@"{"]) {
        NSData *data = [trimmed dataUsingEncoding:NSUTF8StringEncoding];
        id json = data ? [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL] : nil;
        if ([json isKindOfClass:[NSDictionary class]]) {
            NSDictionary *dict = (NSDictionary *)json;
            id p = dict[@"port"];
            id t = dict[@"token"];
            if ([p isKindOfClass:[NSNumber class]] && [t isKindOfClass:[NSString class]]) {
                portValue = (NSNumber *)p;
                tokenValue = (NSString *)t;
            }
        }
    }
    if ([trimmed isEqualToString:@"B2O_QUIT_FOR_UPDATE"]) {
        // The engine verified an update and a detached helper is waiting for us: quit cleanly (stops cameras via
        // applicationShouldTerminate -> /api/shutdown) so the helper can swap the app bundle and relaunch it.
        dispatch_async(dispatch_get_main_queue(), ^{
            [NSApp terminate:nil];
        });
        return;
    }
    if (portValue == nil || tokenValue == nil) {
        if (trimmed.length > 0) {
            NSLog(@"ui_server: %@", trimmed);
        }
        return;
    }
    __weak AppDelegate *weakSelf = self;
    dispatch_async(dispatch_get_main_queue(), ^{
        AppDelegate *strongSelf = weakSelf;
        if (strongSelf == nil || strongSelf.handshakeDone) {
            return;
        }
        strongSelf.handshakeDone = YES;
        [strongSelf.handshakeTimer invalidate];
        strongSelf.handshakeTimer = nil;
        strongSelf.port = portValue.integerValue;
        strongSelf.token = tokenValue;
        [strongSelf showMainWindow];
    });
}

#pragma mark - Window

- (void)showMainWindow {
    if (self.window == nil) {
        NSWindowStyleMask style = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
                                  NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable |
                                  NSWindowStyleMaskFullSizeContentView;
        NSWindow *win = [[NSWindow alloc] initWithContentRect:NSMakeRect(0, 0, 1120, 740)
                                                    styleMask:style
                                                      backing:NSBackingStoreBuffered
                                                        defer:NO];
        win.title = @"Browser2ONVIF";
        win.titlebarAppearsTransparent = YES;
        win.titleVisibility = NSWindowTitleHidden;
        win.movableByWindowBackground = NO;
        win.minSize = NSMakeSize(860, 580);
        win.backgroundColor = [NSColor colorWithName:nil dynamicProvider:^NSColor *(NSAppearance *appearance) {
            NSAppearanceName match = [appearance bestMatchFromAppearancesWithNames:@[ NSAppearanceNameDarkAqua, NSAppearanceNameAqua ]];
            if ([match isEqualToString:NSAppearanceNameDarkAqua]) {
                return [NSColor colorWithSRGBRed:0x0D / 255.0 green:0x11 / 255.0 blue:0x17 / 255.0 alpha:1.0];
            }
            return [NSColor colorWithSRGBRed:0xF5 / 255.0 green:0xF7 / 255.0 blue:0xFA / 255.0 alpha:1.0];
        }];
        win.releasedWhenClosed = NO;
        win.delegate = self;
        // Restore the saved placement, clamped to the screens connected now (never opens off-screen).
        NSRect savedFrame = NSZeroRect;
        BOOL savedZoomed = NO, savedFullscreen = NO;
        BOOL haveSaved = B2OLoadWindowState(&savedFrame, &savedZoomed, &savedFullscreen);
        NSRect target = B2OClampFrame(savedFrame, haveSaved, B2OMonitorFrames(), win.minSize, NSMakeSize(1120, 740));
        [win setFrame:target display:NO];
        self.normalFrame = target;
        self.hasNormalFrame = YES;
        self.restoreZoomed = haveSaved && savedZoomed;
        self.restoreFullscreen = haveSaved && savedFullscreen;

        WKWebViewConfiguration *config = [[WKWebViewConfiguration alloc] init];
        config.websiteDataStore = [WKWebsiteDataStore nonPersistentDataStore];
        // Appearance bridge: app.js posts "system" / "dark" / "light" to window.webkit.messageHandlers.theme.
        // The saved choice is injected before app.js runs, because localStorage does not survive a relaunch
        // (the server port, and so the page origin, changes every launch).
        NSString *bootSource = [NSString stringWithFormat:@"window.__B2O_NATIVE_THEME = \"%@\";", [self savedTheme]];
        WKUserScript *boot = [[WKUserScript alloc] initWithSource:bootSource
                                                    injectionTime:WKUserScriptInjectionTimeAtDocumentStart
                                                 forMainFrameOnly:YES];
        [config.userContentController addUserScript:boot];
        [config.userContentController addScriptMessageHandler:self name:@"theme"];

        NSRect bounds = win.contentView ? win.contentView.bounds : NSZeroRect;
        WKWebView *web = [[WKWebView alloc] initWithFrame:bounds configuration:config];
        web.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
        [web setValue:@NO forKey:@"drawsBackground"];
        web.UIDelegate = self;
        web.navigationDelegate = self;
        win.contentView = web;

        NSString *address = [NSString stringWithFormat:@"http://127.0.0.1:%ld/?token=%@", (long)self.port, self.token];
        NSURL *url = [NSURL URLWithString:address];
        if (url != nil) {
            [web loadRequest:[NSURLRequest requestWithURL:url]];
        }
        self.window = win;
        self.webView = web;
    }
    [NSApp setActivationPolicy:NSApplicationActivationPolicyRegular];
    [self.window makeKeyAndOrderFront:nil];
    [NSApp activateIgnoringOtherApps:YES];
    if (self.restoreZoomed || self.restoreFullscreen) {   // once, on the first show
        BOOL zoom = self.restoreZoomed, full = self.restoreFullscreen;
        self.restoreZoomed = NO;
        self.restoreFullscreen = NO;
        self.ignoreFramesUntil = [NSDate dateWithTimeIntervalSinceNow:2.0];
        dispatch_async(dispatch_get_main_queue(), ^{
            if (full) {
                [self.window toggleFullScreen:nil];
            } else if (zoom && !self.window.isZoomed) {
                [self.window zoom:nil];
            }
        });
    }
}

#pragma mark - Window placement memory (delegate hooks)

// Remember the normal frame; zoom / full-screen animations are skipped so a half-animated frame is never saved.
- (void)captureWindowState {
    NSWindow *win = self.window;
    if (win == nil || (self.ignoreFramesUntil != nil && [self.ignoreFramesUntil timeIntervalSinceNow] > 0)) {
        return;
    }
    BOOL full = (win.styleMask & NSWindowStyleMaskFullScreen) != 0;
    if (!full && !win.isZoomed && !win.isMiniaturized) {
        self.normalFrame = win.frame;
        self.hasNormalFrame = YES;
    }
}

- (void)saveWindowStateNow {
    [self.stateSaveTimer invalidate];
    self.stateSaveTimer = nil;
    NSWindow *win = self.window;
    if (win == nil) {
        return;
    }
    [self captureWindowState];
    if (!self.hasNormalFrame) {
        return;
    }
    BOOL full = (win.styleMask & NSWindowStyleMaskFullScreen) != 0;
    B2OSaveWindowState(self.normalFrame, !full && win.isZoomed, full);
}

// Debounced: dragging or live-resizing fires continuously, so write the file half a second after the last change.
- (void)scheduleWindowStateSave {
    [self captureWindowState];
    [self.stateSaveTimer invalidate];
    __weak AppDelegate *weakSelf = self;
    self.stateSaveTimer = [NSTimer scheduledTimerWithTimeInterval:0.5 repeats:NO block:^(NSTimer *timer) {
        [weakSelf saveWindowStateNow];
    }];
}

- (void)windowDidMove:(NSNotification *)notification { [self scheduleWindowStateSave]; }
- (void)windowDidResize:(NSNotification *)notification { [self scheduleWindowStateSave]; }
- (void)windowDidEndLiveResize:(NSNotification *)notification { [self scheduleWindowStateSave]; }
- (void)windowDidEnterFullScreen:(NSNotification *)notification { [self scheduleWindowStateSave]; }
- (void)windowDidExitFullScreen:(NSNotification *)notification { [self scheduleWindowStateSave]; }

- (BOOL)windowShouldZoom:(NSWindow *)window toFrame:(NSRect)newFrame {
    if (!window.isZoomed) {   // about to zoom: freeze the current frame as the one to restore
        [self captureWindowState];
    }
    self.ignoreFramesUntil = [NSDate dateWithTimeIntervalSinceNow:1.0];
    [self scheduleWindowStateSave];
    return YES;
}

- (void)windowWillEnterFullScreen:(NSNotification *)notification {
    [self captureWindowState];
    self.ignoreFramesUntil = [NSDate dateWithTimeIntervalSinceNow:2.0];
}

- (void)windowWillExitFullScreen:(NSNotification *)notification {
    self.ignoreFramesUntil = [NSDate dateWithTimeIntervalSinceNow:2.0];
}

- (void)applicationWillTerminate:(NSNotification *)notification {
    [self saveWindowStateNow];
}

- (void)showWindowAction:(id)sender {
    if (self.handshakeDone) {
        [self showMainWindow];
    }
}

- (BOOL)windowShouldClose:(NSWindow *)sender {
    [self saveWindowStateNow];
    [sender orderOut:nil];   // keep running in the menu bar
    return NO;
}

- (BOOL)applicationShouldHandleReopen:(NSApplication *)sender hasVisibleWindows:(BOOL)flag {
    if (self.handshakeDone) {
        [self showMainWindow];
    }
    return YES;
}

#pragma mark - WKUIDelegate (alert / confirm / file picker from app.js)

// <input type="file"> (Import configuration, overlay images): WKWebView shows no picker unless the app does.
- (void)webView:(WKWebView *)webView runOpenPanelWithParameters:(WKOpenPanelParameters *)parameters
    initiatedByFrame:(WKFrameInfo *)frame completionHandler:(void (^)(NSArray<NSURL *> *URLs))completionHandler {
    NSOpenPanel *panel = [NSOpenPanel openPanel];
    panel.canChooseFiles = YES;
    panel.canChooseDirectories = NO;
    panel.allowsMultipleSelection = parameters.allowsMultipleSelection;
    completionHandler([panel runModal] == NSModalResponseOK ? panel.URLs : nil);
}

- (void)webView:(WKWebView *)webView runJavaScriptAlertPanelWithMessage:(NSString *)message
    initiatedByFrame:(WKFrameInfo *)frame completionHandler:(void (^)(void))completionHandler {
    NSAlert *alert = [[NSAlert alloc] init];
    alert.messageText = message;
    [alert addButtonWithTitle:@"OK"];
    [alert runModal];
    completionHandler();
}

- (void)webView:(WKWebView *)webView runJavaScriptConfirmPanelWithMessage:(NSString *)message
    initiatedByFrame:(WKFrameInfo *)frame completionHandler:(void (^)(BOOL result))completionHandler {
    NSAlert *alert = [[NSAlert alloc] init];
    alert.messageText = message;
    [alert addButtonWithTitle:@"OK"];
    [alert addButtonWithTitle:@"Cancel"];
    completionHandler([alert runModal] == NSAlertFirstButtonReturn);
}

#pragma mark - WKNavigationDelegate (the window only ever shows the local UI server)

- (BOOL)isLocalUIURL:(NSURL *)url {
    if (url == nil) {
        return NO;
    }
    NSString *scheme = url.scheme.lowercaseString;
    if ([scheme isEqualToString:@"about"]) {
        return [url.absoluteString isEqualToString:@"about:blank"];
    }
    return [scheme isEqualToString:@"http"] &&
           [url.host isEqualToString:@"127.0.0.1"] &&
           url.port != nil && url.port.integerValue == self.port;
}

- (void)webView:(WKWebView *)webView
    decidePolicyForNavigationAction:(WKNavigationAction *)navigationAction
                    decisionHandler:(void (^)(WKNavigationActionPolicy))decisionHandler {
    NSURL *url = navigationAction.request.URL;
    if ([self isLocalUIURL:url]) {
        decisionHandler(WKNavigationActionPolicyAllow);
        return;
    }
    // Anything else (a link, a redirect) never loads in this window. Plain web links open in the browser.
    NSString *scheme = url.scheme.lowercaseString;
    if (navigationAction.navigationType == WKNavigationTypeLinkActivated &&
        ([scheme isEqualToString:@"http"] || [scheme isEqualToString:@"https"])) {
        [[NSWorkspace sharedWorkspace] openURL:url];
    }
    decisionHandler(WKNavigationActionPolicyCancel);
}

#pragma mark - Appearance (WKScriptMessageHandler)

- (void)userContentController:(WKUserContentController *)userContentController
      didReceiveScriptMessage:(WKScriptMessage *)message {
    if (![message.name isEqualToString:@"theme"] || ![message.body isKindOfClass:[NSString class]]) {
        return;
    }
    if (![self isLocalUIURL:message.frameInfo.request.URL]) {
        return;   // only the local UI page may change the appearance setting
    }
    NSString *mode = (NSString *)message.body;
    if (![mode isEqualToString:@"system"] && ![mode isEqualToString:@"dark"] && ![mode isEqualToString:@"light"]) {
        return;
    }
    [[NSUserDefaults standardUserDefaults] setObject:mode forKey:kThemeDefaultsKey];
    [self applyAppearance:mode];
}

- (void)applyAppearance:(NSString *)mode {
    if ([mode isEqualToString:@"dark"]) {
        NSApp.appearance = [NSAppearance appearanceNamed:NSAppearanceNameDarkAqua];
    } else if ([mode isEqualToString:@"light"]) {
        NSApp.appearance = [NSAppearance appearanceNamed:NSAppearanceNameAqua];
    } else {
        NSApp.appearance = nil;   // follow macOS
    }
    [self.window invalidateShadow];
}

#pragma mark - Menus

- (void)buildStatusItem {
    NSStatusItem *item = [[NSStatusBar systemStatusBar] statusItemWithLength:NSVariableStatusItemLength];
    NSImage *image = [NSImage imageWithSystemSymbolName:@"video.fill" accessibilityDescription:@"Browser2ONVIF"];
    if (image != nil) {
        image.template = YES;
        item.button.image = image;
    } else {
        item.button.title = @"B2O";
    }
    NSMenu *menu = [[NSMenu alloc] init];
    [menu addItemWithTitle:@"Show Browser2ONVIF" action:@selector(showWindowAction:) keyEquivalent:@""].target = self;
    [menu addItem:[NSMenuItem separatorItem]];
    [menu addItemWithTitle:@"Start All Cameras" action:@selector(startAll:) keyEquivalent:@""].target = self;
    [menu addItemWithTitle:@"Stop All Cameras" action:@selector(stopAll:) keyEquivalent:@""].target = self;
    [menu addItem:[NSMenuItem separatorItem]];
    [menu addItemWithTitle:@"Quit Browser2ONVIF" action:@selector(terminate:) keyEquivalent:@"q"];
    item.menu = menu;
    self.statusItem = item;
}

- (void)buildMainMenu {
    NSMenu *mainMenu = [[NSMenu alloc] init];

    NSMenuItem *appItem = [[NSMenuItem alloc] init];
    NSMenu *appMenu = [[NSMenu alloc] init];
    [appMenu addItemWithTitle:@"About Browser2ONVIF" action:@selector(orderFrontStandardAboutPanel:) keyEquivalent:@""];
    [appMenu addItemWithTitle:@"Check for Updates…" action:@selector(checkForUpdates:) keyEquivalent:@""].target = self;
    [appMenu addItem:[NSMenuItem separatorItem]];
    [appMenu addItemWithTitle:@"Hide Browser2ONVIF" action:@selector(hide:) keyEquivalent:@"h"];
    NSMenuItem *others = [appMenu addItemWithTitle:@"Hide Others" action:@selector(hideOtherApplications:) keyEquivalent:@"h"];
    others.keyEquivalentModifierMask = NSEventModifierFlagCommand | NSEventModifierFlagOption;
    [appMenu addItemWithTitle:@"Show All" action:@selector(unhideAllApplications:) keyEquivalent:@""];
    [appMenu addItem:[NSMenuItem separatorItem]];
    [appMenu addItemWithTitle:@"Quit Browser2ONVIF" action:@selector(terminate:) keyEquivalent:@"q"];
    appItem.submenu = appMenu;
    [mainMenu addItem:appItem];

    NSMenuItem *editItem = [[NSMenuItem alloc] init];
    NSMenu *editMenu = [[NSMenu alloc] initWithTitle:@"Edit"];
    [editMenu addItemWithTitle:@"Undo" action:NSSelectorFromString(@"undo:") keyEquivalent:@"z"];
    NSMenuItem *redo = [editMenu addItemWithTitle:@"Redo" action:NSSelectorFromString(@"redo:") keyEquivalent:@"z"];
    redo.keyEquivalentModifierMask = NSEventModifierFlagCommand | NSEventModifierFlagShift;
    [editMenu addItem:[NSMenuItem separatorItem]];
    [editMenu addItemWithTitle:@"Cut" action:@selector(cut:) keyEquivalent:@"x"];
    [editMenu addItemWithTitle:@"Copy" action:@selector(copy:) keyEquivalent:@"c"];
    [editMenu addItemWithTitle:@"Paste" action:@selector(paste:) keyEquivalent:@"v"];
    [editMenu addItemWithTitle:@"Select All" action:@selector(selectAll:) keyEquivalent:@"a"];
    editItem.submenu = editMenu;
    [mainMenu addItem:editItem];

    NSMenuItem *windowItem = [[NSMenuItem alloc] init];
    NSMenu *windowMenu = [[NSMenu alloc] initWithTitle:@"Window"];
    [windowMenu addItemWithTitle:@"Close" action:@selector(performClose:) keyEquivalent:@"w"];
    [windowMenu addItemWithTitle:@"Minimize" action:@selector(performMiniaturize:) keyEquivalent:@"m"];
    [windowMenu addItemWithTitle:@"Reload" action:@selector(reloadPage:) keyEquivalent:@"r"].target = self;
    windowItem.submenu = windowMenu;
    [mainMenu addItem:windowItem];
    NSApp.windowsMenu = windowMenu;

    NSApp.mainMenu = mainMenu;
}

- (void)checkForUpdates:(id)sender {
    if (self.handshakeDone) {
        [self showMainWindow];
    }
    [self.webView evaluateJavaScript:@"window.triggerCheckForUpdates && window.triggerCheckForUpdates()"
                   completionHandler:nil];
}

- (void)reloadPage:(id)sender {
    [self.webView reload];
}

#pragma mark - API calls

- (void)post:(NSString *)path timeout:(NSTimeInterval)timeout {
    if (self.port <= 0) {
        return;
    }
    NSString *address = [NSString stringWithFormat:@"http://127.0.0.1:%ld%@", (long)self.port, path];
    NSURL *url = [NSURL URLWithString:address];
    if (url == nil) {
        return;
    }
    NSMutableURLRequest *request = [NSMutableURLRequest requestWithURL:url
                                                           cachePolicy:NSURLRequestReloadIgnoringLocalCacheData
                                                       timeoutInterval:timeout];
    request.HTTPMethod = @"POST";
    [request setValue:self.token forHTTPHeaderField:@"X-Auth-Token"];
    [request setValue:@"application/json" forHTTPHeaderField:@"Content-Type"];
    request.HTTPBody = [@"{}" dataUsingEncoding:NSUTF8StringEncoding];
    NSURLSessionDataTask *dataTask = [[NSURLSession sharedSession] dataTaskWithRequest:request
        completionHandler:^(NSData *data, NSURLResponse *response, NSError *error) {
            if (error != nil) {
                NSLog(@"POST %@ failed: %@", path, error.localizedDescription);
            }
        }];
    [dataTask resume];
}

- (void)startAll:(id)sender {
    [self post:@"/api/cameras/start-all" timeout:10];
}

- (void)stopAll:(id)sender {
    [self post:@"/api/cameras/stop-all" timeout:10];
}

#pragma mark - Quit

- (NSApplicationTerminateReply)applicationShouldTerminate:(NSApplication *)sender {
    [self saveWindowStateNow];
    NSTask *task = self.python;
    if (task == nil || !task.running) {
        return NSTerminateNow;
    }
    self.quitting = YES;
    [self post:@"/api/shutdown" timeout:5];
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:8.0];
        while (task.running && [deadline timeIntervalSinceNow] > 0) {
            [NSThread sleepForTimeInterval:0.1];
        }
        if (task.running) {
            [task terminate];
            [NSThread sleepForTimeInterval:1.0];
            if (task.running) {
                kill(task.processIdentifier, SIGKILL);
            }
        }
        dispatch_async(dispatch_get_main_queue(), ^{
            [NSApp replyToApplicationShouldTerminate:YES];
        });
    });
    return NSTerminateLater;
}

#pragma mark - Errors

- (void)failWithMessage:(NSString *)message detail:(NSString *)detail {
    self.quitting = YES;
    [self.handshakeTimer invalidate];
    self.handshakeTimer = nil;
    NSTask *task = self.python;
    if (task != nil && task.running) {
        [task terminate];
    }
    NSAlert *alert = [[NSAlert alloc] init];
    alert.alertStyle = NSAlertStyleCritical;
    alert.messageText = message;
    alert.informativeText = detail;
    [alert addButtonWithTitle:@"Quit"];
    [NSApp activateIgnoringOtherApps:YES];
    [alert runModal];
    self.python = nil;
    [NSApp terminate:nil];
}

@end

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSApplication *app = [NSApplication sharedApplication];
        AppDelegate *delegate = [[AppDelegate alloc] init];   // NSApp.delegate is weak; this local keeps it alive
        app.delegate = delegate;
        [app setActivationPolicy:NSApplicationActivationPolicyRegular];
        [app run];
    }
    return 0;
}
