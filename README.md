# 拉压台测力探头试跑 / 直载诊断 / 常驻会话服务

## 背景与问题根因

拉压台把 A、B 两款测力探头的插件装在一起后，对 A 去皮，B 的读数也跟着变。
根因是 **ELF 同名全局符号介入（symbol interposition）**：

- 两套插件导出完全相同的全局符号 `probe_tare` / `probe_convert`；
- 混跑（同一进程、`RTLD_GLOBAL` 装入）时，glibc 动态链接器按**装入顺序**
  把同名符号解析到**最先装入**的那个库，后装库的同名函数永远不会被调用；
- 两路拿到的是同一个函数地址，零点又是该库内部的静态变量，于是
  “给 A 去皮”实际上改了先装库的零点，B 的换算结果一起被污染。

本服务把该现象做成可重复的**试跑 API**，并提供隔离模式作为对照；在此之上新增：

1. **直载诊断**：同进程在线 `dlopen/dlclose` 修正库，一次性 worker 跑完即退；
2. **常驻会话 API**：A、B 各一个长驻 worker，会话期内持续施力也能保住零点，
   并支持在线换挂修正库与“试挂—采纳/拒收”；
3. **两款修正 Linux ELF 库样例**（递进库、清零库），在基座换算结果（“基数”）
   上加补正，每笔换算都返回**实调的基座 Build ID 与修正库 Build ID**。

原 `POST /api/runs` 接口的请求/响应结构保持不变。

## 规则约定

### 基座插件

| 项 | A 插件 | B 插件 |
|---|---|---|
| 换算倍率 | 2 | 3 |
| 库文件 | `lib/libprobe_a.so` | `lib/libprobe_b.so` |
| Build ID（固定） | `aaaa…aaaa`（20 字节） | `bbbb…bbbb`（20 字节） |

### 修正库（与基座同进程直载，独立符号名 `probe_correct_*`，不发生符号介入）

| 项 | 递进库 `libcorr_progressive.so` | 清零库 `libcorr_zero.so` |
|---|---|---|
| Build ID（固定） | `cccc…cccc` | `dddd…dddd` |
| 补正规则 | 第 k 次修正调用补 k | 固定加 5 |
| 库内耗时 | `probe_correct_set_delay_ms` 可设（慢试挂） | 不支持 |
| 异常 | 基数满 40（A 路即原码 25）在库内触发**真实 SIGFPE**，读 25 即报 | 无 |
| 卸库 | 构造函数自钉扎：`dlclose` 返回 0 无错误，**映射与计数保留**，重装接着累加 | 不钉扎：`dlclose` 后**映射完全解除**，析构把基座零点归 0 |

修正库内部再经 `dlsym(RTLD_DEFAULT, ...)` **实调基座** `probe_convert`，
在原基数上加补正；worker 用 `dladdr()` 从基座函数地址与修正函数地址分别
反查 `NT_GNU_BUILD_ID`，逐笔返回两个 Build ID，来源均为实测而非按名推断。

## 场景一：直载诊断（A 以 4 去皮，同进程直载，跑完即退）

`POST /api/diagnostic` 在全新 direct worker 里按 `steps` 顺序执行，
进程结束即回收，零点不跨诊断保留：

| 步骤 | 递进库结果 |
|---|---|
| 去皮原码 4 | 零点 = 4 |
| 挂递进库，读原码 10 | 基数 `(10-4)*2=12`，第 1 次补 1，**得 13** |
| 卸库 | `dlclose` rc=0 无错误，`still_mapped=true`（映射仍在） |
| 重新挂载，再读原码 10 | static 计数留存，第 2 次补 2，**得 14** |
| 不挂库读原码 25（基数 50 ≥ 40） | 库内硬件 `idiv` 零除抛 **SIGFPE**，进程终止，报告 `status=crashed, terminated_by_signal=8` |

| 步骤 | 清零库结果 |
|---|---|
| 去皮原码 4，挂清零库，读原码 10 | 基数 12 + 5，**得 17** |
| 卸库 | `still_mapped=false`，maps 中已无本库；析构调基座 `probe_tare(0)` |
| 裸读原码 10 | 零点已归 0，`(10-0)*2` **变 20** |

请求样例见 `examples/direct_progressive.json`、`examples/direct_zero.json`。

## 场景二：常驻会话 + 慢试挂

`POST /api/sessions` 创建会话，A、B 各自独立长驻 worker、独立零点，
`GET /api/sessions/<id>` 可查**存活 PID、当前零点与映射库**。

**试挂** `POST /api/sessions/<id>/trials`：另起一个一次性 worker，
**试取开测零点**复刻主态后挂载试测；无论结果如何试挂进程都被回收，
**超时或崩溃一律拒收，主会话零点/映射完全不变**。

完整流程（题面给定数值）：

1. A 去皮 4；慢试挂递进库测 10（库内耗时 800ms），在途结果基数 12 + 1 = **13**；
2. 试挂在途期间，主会话 A 读 10 **立返 12**、改 6 去皮**立返**（零点变 6）；
3. **采纳**试挂：主 worker 正式挂载，**保住零点 6**，递进库计数**从 1 起算**，
   连读 10 得 `(10-6)*2+1=`**9**、再读 **10**；
4. 卸递进库（仍留映射）**换清零库**，读 10 得 `8+5=`**13**；
5. 卸清零库：所有存活进程的 maps 中均无其映射，会话把零点重新下发**保住 6**，
   读 10 得 `(10-6)*2=`**8**。

> 清零库析构把基座静态零点归 0 是原生库行为（直载诊断下表现为“卸后裸读变 20”）；
> 常驻会话由服务层在卸库后把会话维护的零点重新 `probe_tare` 下发，
> 因此会话语义下零点不丢。

## 标准试跑（原接口，保持不变）

每轮试跑启动全新 worker 进程，两路零点初值均为 **0**：

- **混跑 mixed**：两套库按请求指定的 `load_order` 装进同一进程，
  两路实际都调用先装库的同名函数（同一进程号、同一 Build ID）；
- **隔离 isolated**：每路一个独立进程，只装入自己的库（`RTLD_LOCAL`），
  交错执行去皮/换算时各自保留零点。

标准操作序列（两路先读原码 10，用原码 4 给 A 去皮，再各读原码 10）：

| 模式 / 装载顺序 | 四次换算读数 | 每笔调用实际所属库 |
|---|---|---|
| 混跑，A 先装 | **20, 20, 12, 12** | 全部 A |
| 混跑，B 先装 | 30, 30, 18, 18 | 全部 B |
| 隔离 | **20, 30, 12, 30** | A 路→A，B 路→B |

## 目录结构

```
.
├── app/                    Python 服务（仅标准库）
│   ├── server.py           HTTP 服务：试跑/直载/会话全部路由
│   ├── runner.py           原试跑 worker 子进程编排与请求校验
│   ├── direct.py           直载诊断：direct worker 编排（跑完即退）
│   ├── session.py          常驻会话：零点维护、挂/卸库、试挂/采纳/拒收
│   └── build_id.py         纯 Python ELF Build ID 读取（服务侧核对）
├── native/                 Linux ELF 样例源码
│   ├── probe.h             基座插件 ABI
│   ├── probe_a.c / probe_b.c   基座插件（倍率 2 / 3，固定 Build ID）
│   ├── correction.h        修正库 ABI（probe_correct_*）
│   ├── corr_progressive.c  递进库（第 k 次加 k、SIGFPE、自钉扎）
│   ├── corr_zero.c         清零库（加 5、卸库无映射、析构归零）
│   └── worker.c            执行器 probe_worker（mixed/isolated/direct）
├── lib/                    构建产物：基座两套 .so + 修正库两套 .so
├── bin/                    构建产物：probe_worker（Linux ELF）
├── examples/               试跑/直载/试挂请求样例
├── scripts/demo.sh         端到端演示
├── scripts/verify_scenarios.py  需求场景逐条核对脚本
├── tests/test_trial.py     原 16 项端到端测试
├── tests/test_session.py   直载/会话/试挂 18 项端到端测试
├── Makefile / Dockerfile / docker-compose.yml
```

## 本地构建与运行

```bash
make                          # 构建 lib/*.so（含两款修正库）与 bin/probe_worker
python3 -m app.server         # 启动服务，监听 0.0.0.0:8080
python3 -m unittest discover -s tests -v   # 全量测试（34 项）
python3 -I scripts/verify_scenarios.py     # 需求场景逐条核对
bash scripts/demo.sh          # 端到端演示（服务启动后另开终端执行）
```

## 通过 Docker Compose 启动

```bash
docker compose up --build     # 镜像内完成 make 构建并启动服务
curl http://127.0.0.1:8080/healthz
```

## API 一览

| 方法与路径 | 说明 |
|---|---|
| `POST /api/runs` | 原试跑接口（mixed/isolated，跑完即退），结构不变 |
| `POST /api/diagnostic` | 直载诊断：`steps` 在线 tare/convert/load/unload/maps |
| `POST /api/sessions` | 创建常驻会话（A、B 长驻 worker），返回 session_id |
| `GET  /api/sessions/<id>` | 会话状态：存活 PID、零点、修正库、映射库 |
| `POST /api/sessions/<id>/ops` | 会话内 `tare`/`convert`（去皮保住零点） |
| `POST /api/sessions/<id>/mount` | 挂载修正库（`library`: `progressive`/`zero`） |
| `POST /api/sessions/<id>/unmount` | 卸载修正库（会话重新保住零点） |
| `POST /api/sessions/<id>/trials` | 试挂：独立进程试测，返回 `pending`/`rejected` |
| `POST /api/sessions/<id>/accept` | 采纳试挂：主 worker 正式挂载 |
| `DELETE /api/sessions/<id>` | 关闭会话并回收两个 worker |
| `GET  /healthz` | 健康检查 + 基座/修正库 Build ID 清单 |

### 直载诊断请求

```json
{
  "channel": "A",
  "steps": [
    {"action": "tare", "raw_code": 4},
    {"action": "load", "library": "progressive", "delay_ms": 0},
    {"action": "convert", "raw_code": 10},
    {"action": "unload"},
    {"action": "maps"}
  ]
}
```

换算结果字段：`base_reading`（基座实调基数）、`reading`（加补正后的最终读数）、
`base_build_id`（实调基座 Build ID）、`correction_build_id`（修正库 Build ID，
未挂库时为 `null`）、`function_build_id`（实际被调函数所属库）。
worker 被库内 SIGFPE 终止时 `status="crashed"`、`terminated_by_signal=8`。

### 试挂请求与拒收

```json
{
  "channel": "A",
  "library": "progressive",
  "delay_ms": 800,
  "timeout": 5,
  "operations": [{"operation": "convert", "raw_code": 10}]
}
```

- 成功：`verdict="pending"`，含 `results`、`start_zero`（试取的开测零点）、
  `trial_pid`（试挂进程，结束即回收）；
- 超时/崩溃：`verdict="rejected"`，`reason` 为 `timeout`/`crash`，
  响应同时回带 `current_zero`、`current_correction` 证明现态未改。

## 直接使用 ELF 执行器（不经过服务）

```bash
# 原混跑：--lib 顺序即装载顺序
printf 'OP\tA\tconvert\t10\n' \
  | ./bin/probe_worker mixed --lib A:$PWD/lib/libprobe_a.so \
                             --lib B:$PWD/lib/libprobe_b.so

# 直载：基座 + 在线挂/卸修正库
printf 'OP\tA\ttare\t4\nLOAD\t%s/lib/libcorr_progressive.so\t0\nOP\tA\tconvert\t10\nUNLOAD\nMAPS\nQUIT\n' "$PWD" \
  | ./bin/probe_worker direct --channel A --lib $PWD/lib/libprobe_a.so
```

## 设计说明

- worker 与服务之间用 stdin/stdout 上的 TSV 行协议
  （`READY`/`RESULT`/`ERROR`，direct 模式另有 `LOAD`/`UNLOAD`/`MAPS`/`QUIT`），
  无第三方依赖；HTTP API 本身完全使用 JSON；
- 修正库刻意使用与基座不同的符号名，避免再次落入同名符号介入；
  其内部通过 `dlsym(RTLD_DEFAULT)` 实调基座函数，“在原基数上加补正”；
- 递进库构造函数 `dlopen` 自身做自钉扎，`dlclose` 后引用计数仍大于 0，
  映射与 static 计数保留；清零库不钉扎，`dlclose` 即解除映射并在析构归零；
- 试挂用独立进程复刻开测零点，主会话 worker 不参与，故在途期间主态
  读/去皮均立返；超时由服务侧 `select` 判定后杀死试挂进程回收；
- 固定 Build ID 通过链接参数 `-Wl,--build-id=0x…` 写入，
  可用 `readelf -n lib/*.so` 复核。
