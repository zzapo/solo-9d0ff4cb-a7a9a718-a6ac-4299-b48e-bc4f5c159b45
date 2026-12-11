#ifndef PROBE_CORRECTION_H
#define PROBE_CORRECTION_H

#include <stdint.h>

/*
 * 修正库 ABI（两款修正 Linux ELF 库样例均实现本 ABI）。
 *
 * 修正库与基座库（libprobe_a.so / libprobe_b.so）装入同一进程，
 * 但刻意使用与基座不同的符号名（probe_correct_*），因此不受同名
 * 全局符号介入影响：基座的 probe_tare/probe_convert 仍由基座库提供，
 * 修正库内部通过 dlsym(RTLD_DEFAULT, ...) 实调基座函数，在基座换算
 * 结果（“基数”）之上再加本库的补正。
 *
 * 每个修正库内部以 static 变量保存自己的补正状态（调用计数/延迟等），
 * 配合 dlclose 的不同语义演示“卸库仍留映射/卸库无映射”两种行为。
 */
#ifdef __cplusplus
extern "C" {
#endif

/* 修正库自检：worker 在 dlopen 后调用，返回 0 表示 ABI 可用。 */
int probe_correct_abi_version(void);

/*
 * 换算修正：返回 基数 + 补正。
 *   base = 基座库 probe_convert(raw_code) 的实调结果；
 * 函数内部还会再次实调基座 probe_convert 核对，并从基座函数地址与
 * 本库函数地址分别反查 Build ID（由 worker 经 dladdr 完成）。
 */
int32_t probe_correct_convert(int32_t raw_code, int32_t base);

/*
 * 去皮通知：worker 在基座 probe_tare 之后调用，修正库可据此感知
 * 新零点（清零库在卸库时把零点归 0 即通过该回调链路实现）。
 */
void probe_correct_tare(int32_t raw_code);

/* 卸库：worker 以 dlclose 语义调用；返回 0 表示无错误。 */
int probe_correct_unload(void);

/* 可选：设置换算耗时（毫秒），不实现则 worker 不调用。 */
void probe_correct_set_delay_ms(int32_t delay_ms);

#ifdef __cplusplus
}
#endif

#endif /* PROBE_CORRECTION_H */
