#import <AppKit/AppKit.h>

@interface SpotlightLauncher : NSObject <NSApplicationDelegate>
@property(nonatomic, strong) NSTask *sessionTask;
@end

@implementation SpotlightLauncher

- (void)showError:(NSString *)detail {
    NSAlert *alert = [[NSAlert alloc] init];
    alert.messageText = NSLocalizedString(@"Could not open ssh-manager", nil);
    alert.informativeText = detail;
    if (@available(macOS 14, *)) {
        [NSApp activate];
    } else {
        [NSApp activateIgnoringOtherApps:YES];
    }
    [alert runModal];
}

- (void)openConnectionDesk:(BOOL)primary {
    NSURL *resource = [NSBundle.mainBundle URLForResource:@"launch"
                                            withExtension:@"command"
                                             subdirectory:@"Manager"];
    NSString *script = resource.path;
    if (script == nil || ![NSFileManager.defaultManager isExecutableFileAtPath:script]) {
        [self showError:NSLocalizedString(
            @"The bundled launch script is missing. Reinstall the app from the project directory.", nil)];
        if (primary) [NSApp terminate:nil];
        return;
    }

    NSTask *task = [[NSTask alloc] init];
    task.executableURL = [NSURL fileURLWithPath:@"/bin/zsh"];
    task.arguments = @[script, @"--browse"];
    task.standardInput = NSFileHandle.fileHandleWithNullDevice;
    task.standardOutput = NSFileHandle.fileHandleWithNullDevice;
    task.standardError = NSFileHandle.fileHandleWithNullDevice;

    __weak SpotlightLauncher *launcher = self;
    task.terminationHandler = ^(NSTask *finished) {
        int status = finished.terminationStatus;
        dispatch_async(dispatch_get_main_queue(), ^{
            if (status != 0) {
                [launcher showError:NSLocalizedString(
                    @"The launch script could not start ssh-manager. Run it from the project directory for details.", nil)];
            }
            if (primary) [NSApp terminate:nil];
        });
    };

    NSError *error = nil;
    if (![task launchAndReturnError:&error]) {
        [self showError:error.localizedDescription];
        if (primary) [NSApp terminate:nil];
        return;
    }
    if (primary) self.sessionTask = task;
}

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    [self openConnectionDesk:YES];
}

- (BOOL)applicationShouldHandleReopen:(NSApplication *)application hasVisibleWindows:(BOOL)visible {
    if (self.sessionTask.running) [self openConnectionDesk:NO];
    return NO;
}

- (void)applicationWillTerminate:(NSNotification *)notification {
    if (self.sessionTask.running) [self.sessionTask terminate];
}
@end

int main(void) {
    @autoreleasepool {
        NSApplication *app = NSApplication.sharedApplication;
        SpotlightLauncher *launcher = [[SpotlightLauncher alloc] init];
        app.delegate = launcher;
        [app run];
    }
    return 0;
}
