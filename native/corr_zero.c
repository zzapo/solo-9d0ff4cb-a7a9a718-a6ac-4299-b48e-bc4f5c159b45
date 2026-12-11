/*
 * 清零修正库 libcorr_zero.so（Linux ELF 样例二）
 *
 * 行为约定（见 README/需求）：
 *   - 与基座库同进程直载，在基座换算结果（基数）上固定加 5：
 *     A 去皮 4 后读原码 10，基数 12，得 17；
 *   - 不做自钉扎：worker dlclose 后引用计数归零，库映射完全解除
 *     （存活进程 /proc/<pid>/maps 中不再有本库）；
 *   - 析构函数经 dlsym(RTLD_DEFAULT, ...) 实调基座 probe_tare(0)，
 *     把基座静态零点归 0——直载诊断下卸库后裸读原码 10 变 20；
 *     常驻会话由服务层把维护中的零点重新下发（re-tare），
 *     因此会话语义下零点不丢（见 app/session.py）。
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdint.h>

#include "correction.h"

typedef void (*base_tare_fn_t)(int32_t);
typedef int32_t (*base_convert_fn_t)(int32_t);

int probe_correct_abi_version(void) {
    return 1;
}

void probe_correct_set_delay_ms(int32_t delay_ms) {
    (void)delay_ms;  /* 清零库不支持耗时注入 */
}

void probe_correct_tare(int32_t raw_code) {
    (void)raw_code;
}

int32_t probe_correct_convert(int32_t raw_code, int32_t base) {
    /* 库内实调基座换算，以实调基数为准，再固定加 5 */
    base_convert_fn_t base_convert =
        (base_convert_fn_t)dlsym(RTLD_DEFAULT, "probe_convert");
    if (base_convert) {
        base = base_convert(raw_code);
    }
    return base + 5;
}

int probe_correct_unload(void) {
    /* 无自钉扎：worker dlclose 后本库即从进程映射解除 */
    return 0;
}

/* 析构在 dlclose 解除映射前执行：把基座零点归 0 */
static void __attribute__((destructor)) zero_fini(void) {
    base_tare_fn_t base_tare = (base_tare_fn_t)dlsym(RTLD_DEFAULT, "probe_tare");
    if (base_tare) {
        base_tare(0);
    }
}
