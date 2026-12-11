# 拉压台测力探头试跑执行器（Linux ELF）
#
# 两套基座插件导出同名全局符号 probe_tare / probe_convert；
# 两款修正库使用独立符号 probe_correct_*，在基座换算结果上加补正。
# 用显式 Build ID 保证各库来源可被逐笔区分和验证。

CC      ?= gcc
# 注意：部分环境的 /usr/local/bin/cc 是受限包装器，显式使用真实 gcc
ifeq ($(CC),cc)
CC       = gcc
endif
CFLAGS  ?= -O2 -g -Wall -Wextra -std=c11
BUILD_A := aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
BUILD_B := bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
# 修正库固定 Build ID（20 字节）：递进库 cccc…，清零库 dddd…
BUILD_CORR_PROG := cccccccccccccccccccccccccccccccc
BUILD_CORR_ZERO := dddddddddddddddddddddddddddddddd

.PHONY: all clean

all: lib/libprobe_a.so lib/libprobe_b.so \
     lib/libcorr_progressive.so lib/libcorr_zero.so bin/probe_worker

lib bin:
	mkdir -p $@

lib/libprobe_a.so: native/probe_a.c native/probe.h | lib
	$(CC) $(CFLAGS) -fPIC -shared -Wl,--build-id=0x$(BUILD_A) \
		-I native -o $@ native/probe_a.c

lib/libprobe_b.so: native/probe_b.c native/probe.h | lib
	$(CC) $(CFLAGS) -fPIC -shared -Wl,--build-id=0x$(BUILD_B) \
		-I native -o $@ native/probe_b.c

# 递进修正库：第 k 次加 k、基数满 40 库内 SIGFPE、自钉扎卸库仍留映射
lib/libcorr_progressive.so: native/corr_progressive.c native/correction.h | lib
	$(CC) $(CFLAGS) -fPIC -shared -Wl,--build-id=0x$(BUILD_CORR_PROG) \
		-I native -o $@ native/corr_progressive.c -ldl

# 清零修正库：固定加 5、卸库无映射、析构把基座零点归 0
lib/libcorr_zero.so: native/corr_zero.c native/correction.h | lib
	$(CC) $(CFLAGS) -fPIC -shared -Wl,--build-id=0x$(BUILD_CORR_ZERO) \
		-I native -o $@ native/corr_zero.c -ldl

bin/probe_worker: native/worker.c native/probe.h native/correction.h | bin
	$(CC) $(CFLAGS) -Wl,--build-id \
		-I native -o $@ native/worker.c -ldl

clean:
	rm -rf lib bin
