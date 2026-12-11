/*
 * 递进修正库 libcorr_progressive.so（Linux ELF 样例一）
 *
 * 行为约定（见 README/需求）：
 *   - 与基座库同进程直载，在基座换算结果（基数）上加补正；
 *   - 第 k 次修正调用补 k：读原码 10（A 去皮 4 后基数 12）第一次得 13；
 *   - 基数满 40（A 路即原码 25）时在库内触发真实 SIGFPE（整数除零），
 *     读 25 即报（进程被 SIGFPE 终止）；
 *   - 耗时可由 probe_correct_set_delay_ms 设置（供慢试挂在途演示）；
 *   - 构造函数里再 dlopen 自身一次做“自钉扎”：worker dlclose 卸库
 *     返回 0（无错误）但引用计数仍 >0，映射与 static 计数都保留；
 *     再次 dlopen 拿到同一个映射，计数接着累加（重装读 10 得 14）。
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <time.h>
#include <unistd.h>

#include "correction.h"

typedef int32_t (*base_convert_fn_t)(int32_t);
typedef void (*base_tare_fn_t)(int32_t);

static int32_t g_call_count = 0;     /* 修正调用计数 k（卸库后因映射保留而留存） */
static int32_t g_delay_ms = 0;       /* 每次换算的库内耗时 */
static void *g_self_handle = NULL;   /* 自钉扎句柄 */

/* 构造函数：dlopen 自身，把动态链接器引用计数顶到 2，卸一次仍留映射 */
static void __attribute__((constructor)) progressive_init(void) {
    Dl_info info;
    if (dladdr((void *)progressive_init, &info) != 0 && info.dli_fname) {
        g_self_handle = dlopen(info.dli_fname, RTLD_NOW | RTLD_LOCAL);
    }
}

int probe_correct_abi_version(void) {
    return 1;
}

void probe_correct_set_delay_ms(int32_t delay_ms) {
    g_delay_ms = delay_ms > 0 ? delay_ms : 0;
}

void probe_correct_tare(int32_t raw_code) {
    /* 递进库不干预基座零点；去皮仅作感知，补正计数不受影响 */
    (void)raw_code;
}

int32_t probe_correct_convert(int32_t raw_code, int32_t base) {
    /* 库内实调基座换算，与 worker 传入的基数互证，保证“在原基数上加补正” */
    base_convert_fn_t base_convert =
        (base_convert_fn_t)dlsym(RTLD_DEFAULT, "probe_convert");
    if (base_convert) {
        int32_t checked = base_convert(raw_code);
        if (checked != base) {
            base = checked;  /* 以库内实调基座的结果为准 */
        }
    }

    if (g_delay_ms > 0) {
        struct timespec ts;
        ts.tv_sec = g_delay_ms / 1000;
        ts.tv_nsec = (long)(g_delay_ms % 1000) * 1000000L;
        nanosleep(&ts, NULL);
    }

    /* 基数满 40：库内触发真实 SIGFPE（默认动作终止本进程）。
     * x86-64 直接执行零除数 idiv 由硬件抛 #DE → 内核投递 SIGFPE；
     * 其它架构以 volatile 除零 + raise(SIGFPE) 兜底。 */
    if (base >= 40) {
        volatile int32_t zero = 0;
#if defined(__x86_64__)
        int32_t crash = 0;
        __asm__ volatile("xorl %%edx, %%edx\n\t"
                         "movl $1, %%eax\n\t"
                         "idivl %[z]\n\t"
                         "movl %%eax, %[c]"
                         : [c] "=m"(crash)
                         : [z] "r"((int32_t)zero)
                         : "edx", "eax", "cc");
        (void)crash;
#else
        (void)(1 / zero);
#endif
        raise(SIGFPE);
        _exit(128 + 8);  /* 不可达：SIGFPE 默认已终止进程 */
    }

    g_call_count += 1;             /* 第 k 次调用补 k */
    return base + g_call_count;
}

int probe_correct_unload(void) {
    /* 不释放自钉扎句柄：worker 的 dlclose 无错误返回，但本库映射保留 */
    (void)g_self_handle;
    return 0;
}
