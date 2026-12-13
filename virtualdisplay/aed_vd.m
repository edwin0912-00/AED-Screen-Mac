// aed_vd — створює віртуальний дисплей (extended) через приватний CoreGraphics
// API CGVirtualDisplay. Та сама техніка, що в open-source DeskPad / BetterDummy.
// Дисплей існує, доки живий цей процес; при завершенні — автоматично зникає.
//
// Збірка:  clang -fobjc-arc -framework Foundation -framework CoreGraphics \
//                 -o aed_vd aed_vd.m
// Запуск:  ./aed_vd <width> <height> [refreshHz] [name]
// Вивід:   "DISPLAY_ID <CGDirectDisplayID>" у stdout, далі тримає рантайм.
//
// Команди через stdin (після запуску):
//   RESIZE <w> <h>  — змінює роздільність ІСНУЮЧОГО дисплея (без рекреації/реарранжу)

#import <Foundation/Foundation.h>
#import <CoreGraphics/CoreGraphics.h>
#include <fcntl.h>
#include <unistd.h>
#include <pthread.h>

// --- Приватні інтерфейси CoreGraphics (reverse-engineered, як у BetterDummy) ---
@interface CGVirtualDisplayMode : NSObject
- (instancetype)initWithWidth:(NSUInteger)w height:(NSUInteger)h refreshRate:(double)r;
@property(readonly) NSUInteger width;
@property(readonly) NSUInteger height;
@property(readonly) double refreshRate;
@end

@interface CGVirtualDisplaySettings : NSObject
- (instancetype)init;
@property(retain) NSArray<CGVirtualDisplayMode *> *modes;
@property unsigned int hiDPI;
@end

@interface CGVirtualDisplayDescriptor : NSObject
- (instancetype)init;
@property(retain) dispatch_queue_t queue;
@property(copy) NSString *name;
@property CGSize sizeInMillimeters;
@property unsigned int maxPixelsWide;
@property unsigned int maxPixelsHigh;
@property CGPoint redPrimary;
@property CGPoint greenPrimary;
@property CGPoint bluePrimary;
@property CGPoint whitePoint;
@property unsigned int serialNum;
@property unsigned int productID;
@property unsigned int vendorID;
@property(copy) void (^terminationHandler)(id, id);
@end

@interface CGVirtualDisplay : NSObject
- (instancetype)initWithDescriptor:(CGVirtualDisplayDescriptor *)descriptor;
- (BOOL)applySettings:(CGVirtualDisplaySettings *)settings;
@property(readonly) unsigned int displayID;
@end

// Глобальне посилання, щоб дисплей жив увесь час роботи процесу.
static CGVirtualDisplay *gDisplay = nil;

// Класи зберігаємо глобально для використання в обробнику RESIZE.
static Class gSetCls  = nil;
static Class gModeCls = nil;

// Прапор: поточна операція RESIZE. Поки встановлено, terminationHandler НЕ завершує процес
// (macOS може тимчасово "знімати" дисплей під час applySettings).
static volatile int gResizing = 0;

// Вимкнути дзеркало для нашого дисплея і поставити його праворуч від решти,
// а головним лишити той екран, що був головним до створення віртуального.
static void arrange_extended(CGDirectDisplayID vd, CGDirectDisplayID keepMain) {
    // macOS часто піднімає новий віртуальний дисплей У ДЗЕРКАЛІ з головним —
    // тоді vd НЕ з'являється окремим записом у CGGetActiveDisplayList (він
    // прихований у mirror-set), а головний екран показує порожній vd = БІЛИЙ
    // екран. Тому НЕ ґейтимо на присутність vd у списку: просто розриваємо
    // дзеркало і для vd, і для головного, ставимо vd праворуч, і повторюємо,
    // доки vd не вийде з дзеркала.
    for (int attempt = 0; attempt < 25; attempt++) {
        CGDirectDisplayID active[16];
        uint32_t n = 0;
        CGGetActiveDisplayList(16, active, &n);
        double rightEdge = 0;
        for (uint32_t i = 0; i < n; i++) {
            if (active[i] == vd) continue;
            CGRect r = CGDisplayBounds(active[i]);
            if (CGRectGetMaxX(r) > rightEdge) rightEdge = CGRectGetMaxX(r);
        }
        CGDisplayConfigRef cfg;
        if (CGBeginDisplayConfiguration(&cfg) != kCGErrorSuccess) { usleep(120000); continue; }
        CGConfigureDisplayMirrorOfDisplay(cfg, vd, kCGNullDirectDisplay);            // vd — без дзеркала
        if (keepMain) CGConfigureDisplayMirrorOfDisplay(cfg, keepMain, kCGNullDirectDisplay); // main — без дзеркала
        if (keepMain) CGConfigureDisplayOrigin(cfg, keepMain, 0, 0);                 // головний у (0,0)
        CGConfigureDisplayOrigin(cfg, vd, (int32_t)rightEdge, 0);                    // vd праворуч
        CGCompleteDisplayConfiguration(cfg, kCGConfigureForSession);
        usleep(220000);
        if (!CGDisplayIsInMirrorSet(vd)) return;   // успіх: vd тепер extended
    }
}

// Обробити одну stdin-команду (рядок без '\n').
static void handle_command(NSString *line) {
    if (!line || line.length == 0) return;

    unsigned int w = 0, h = 0;
    if (sscanf(line.UTF8String, "RESIZE %u %u", &w, &h) == 2 && w > 0 && h > 0) {
        // Резайз існуючого дисплея без рекреації і без повторного arrange_extended.
        dispatch_async(dispatch_get_main_queue(), ^{
            // Захищаємо від terminationHandler під час applySettings.
            __atomic_store_n(&gResizing, 1, __ATOMIC_SEQ_CST);
            CGVirtualDisplayMode *mode =
                [[gModeCls alloc] initWithWidth:w height:h refreshRate:60.0];
            CGVirtualDisplaySettings *settings = [[gSetCls alloc] init];
            settings.hiDPI = 0;
            settings.modes = @[ mode ];
            BOOL ok = [gDisplay applySettings:settings];
            // applySettings лише РЕЄСТРУЄ режим; активну роздільність треба
            // перемкнути окремо через CGConfigureDisplayWithDisplayMode.
            CGDirectDisplayID did = gDisplay.displayID;
            BOOL switched = NO;
            for (int t = 0; t < 12 && !switched; t++) {
                CFArrayRef modes = CGDisplayCopyAllDisplayModes(did, NULL);
                if (modes) {
                    for (CFIndex i = 0; i < CFArrayGetCount(modes); i++) {
                        CGDisplayModeRef m = (CGDisplayModeRef)CFArrayGetValueAtIndex(modes, i);
                        if (CGDisplayModeGetWidth(m) == w && CGDisplayModeGetHeight(m) == h) {
                            CGDisplayConfigRef cfg;
                            if (CGBeginDisplayConfiguration(&cfg) == kCGErrorSuccess) {
                                CGConfigureDisplayWithDisplayMode(cfg, did, m, NULL);
                                CGCompleteDisplayConfiguration(cfg, kCGConfigureForSession);
                                switched = YES;
                            }
                            break;
                        }
                    }
                    CFRelease(modes);
                }
                if (!switched) usleep(120000);  // режим ще не з'явився — чекаємо
            }
            __atomic_store_n(&gResizing, 0, __ATOMIC_SEQ_CST);
            fprintf(stderr, "RESIZED %u %u (ok=%d switched=%d)\n", w, h, ok, switched);
            fflush(stderr);
        });
    }
    // Невідомі/порожні рядки ігноруємо.
}

// Окремий потік: блокуюче читання stdin рядок за рядком (надійніше за
// dispatch_source — без ARC/scope-нюансів). Кожен рядок → handle_command,
// яка вже диспатчить applySettings на main-чергу.
static void *stdin_thread(void *arg) {
    (void)arg;
    char line[512];
    while (fgets(line, sizeof(line), stdin) != NULL) {
        NSString *s = [[NSString stringWithUTF8String:line]
            stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        handle_command(s);
    }
    return NULL;  // EOF на stdin — потік завершується, процес живе далі (SIGTERM завершить)
}

static void setup_stdin_reader(void) {
    pthread_t t;
    if (pthread_create(&t, NULL, stdin_thread, NULL) == 0) {
        pthread_detach(t);
    }
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        unsigned int width  = (argc > 1) ? (unsigned int)atoi(argv[1]) : 1280;
        unsigned int height = (argc > 2) ? (unsigned int)atoi(argv[2]) : 800;
        double refresh      = (argc > 3) ? atof(argv[3]) : 60.0;
        NSString *name      = (argc > 4) ? @(argv[4]) : @"AED Screen";

        // Запам'ятати поточний головний екран, щоб повернути його головним.
        CGDirectDisplayID preMain = CGMainDisplayID();

        Class descCls = NSClassFromString(@"CGVirtualDisplayDescriptor");
        gSetCls  = NSClassFromString(@"CGVirtualDisplaySettings");
        gModeCls = NSClassFromString(@"CGVirtualDisplayMode");
        Class dispCls = NSClassFromString(@"CGVirtualDisplay");
        if (!descCls || !gSetCls || !gModeCls || !dispCls) {
            fprintf(stderr, "ERROR: CGVirtualDisplay API недоступний на цій macOS\n");
            return 2;
        }

        CGVirtualDisplayDescriptor *desc = [[descCls alloc] init];
        desc.queue = dispatch_queue_create("tech.aed.screen.vd", DISPATCH_QUEUE_SERIAL);
        desc.name = name;
        // Великий фіксований фізичний розмір (1040×1040 мм ≈ ~100 DPI для 4K) →
        // macOS завжди сприймає дисплей як низько-DPI (non-retina, 1:1 пікселі)
        // незалежно від поточної орієнтації/роздільності.
        desc.sizeInMillimeters = CGSizeMake(1040.0, 1040.0);
        // Великий максимум → підтримує будь-яку орієнтацію (landscape/portrait)
        // без потреби рекреювати дисплей.
        desc.maxPixelsWide = 4096;
        desc.maxPixelsHigh = 4096;
        desc.redPrimary    = CGPointMake(0.640, 0.330);
        desc.greenPrimary  = CGPointMake(0.300, 0.600);
        desc.bluePrimary   = CGPointMake(0.150, 0.060);
        desc.whitePoint    = CGPointMake(0.3127, 0.3290);
        desc.productID = 0x1234;
        desc.vendorID  = 0xAED0;
        desc.serialNum = 0x0001;
        desc.terminationHandler = ^(id a, id b) {
            if (gResizing) {
                // Тимчасове завершення під час applySettings — ігноруємо.
                fprintf(stderr, "virtual display terminated during resize (ignored)\n");
                return;
            }
            fprintf(stderr, "virtual display terminated\n");
            exit(0);
        };

        gDisplay = [[dispCls alloc] initWithDescriptor:desc];
        if (!gDisplay) {
            fprintf(stderr, "ERROR: не вдалося створити CGVirtualDisplay\n");
            return 3;
        }

        CGVirtualDisplaySettings *settings = [[gSetCls alloc] init];
        settings.hiDPI = 0;  // 1:1 пікселі — простіше для захоплення/стріму
        CGVirtualDisplayMode *mode =
            [[gModeCls alloc] initWithWidth:width height:height refreshRate:refresh];
        settings.modes = @[ mode ];

        if (![gDisplay applySettings:settings]) {
            fprintf(stderr, "ERROR: applySettings повернув false\n");
            return 4;
        }

        unsigned int did = gDisplay.displayID;
        // arrange_extended викликається ОДИН РАЗ тут — ніколи при RESIZE.
        arrange_extended(did, preMain);  // un-mirror + поставити праворуч
        printf("DISPLAY_ID %u\n", did);
        fflush(stdout);

        // Налаштовуємо читання команд зі stdin (наприклад "RESIZE 800 1280").
        setup_stdin_reader();

        // Тримаємо процес живим → дисплей лишається під'єднаним.
        signal(SIGTERM, SIG_DFL);
        [[NSRunLoop currentRunLoop] run];
    }
    return 0;
}
