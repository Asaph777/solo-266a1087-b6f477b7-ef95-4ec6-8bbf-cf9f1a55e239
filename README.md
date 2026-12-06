# 单跳 PFC 水线试配（Flask）

训练机柜更换更长链路后，网管用来给交换机接收队列重新定 PFC（Priority Flow
Control）高/低水线的单跳试配工具。填入链路参数与一批进入上游的帧，自动搜索
一对能让整批帧**无损出队**的水线；无解时给出失败逐拍回放和原因。

## 仿真语义（离散拍，tick 从 1 开始）

每一拍严格按以下顺序处理，数据帧与 PAUSE/RESUME 控制信号使用**同一个单程延迟 D**：

1. **信号到达上游**：若本拍有控制信号到达，上游先切换「发送 / 暂停」状态；
2. **上游发送**：本拍新进入的帧与历史滞留帧合并，按每拍发送上限 `S` 发入链路；
   暂停状态下一帧不发，未发出的帧全部留在上游；
3. **数据到达入队**：链路上 D 拍前发出的帧到达交换机接收队列，队列容量 `C`
   装不下的部分记为丢帧；
4. **出队**：按每拍出队上限 `R` 出队；
5. **水线判定（出队后）**：非暂停态下队列 `q >= H` 发 PAUSE；暂停态下
   `q <= L` 发 RESUME（滞回，防抖动）。信号经 D 拍延迟后才到达上游。

## 页面功能

- **自动搜索**（`POST /api/search`）：固定 L=0 扫描全部高水线，取能无损的
  最小 H（PAUSE 最早、保护余量最大），再取该 H 下仍能无损的最大 L（RESUME
  最早）。展示队列峰值、PAUSE 次数、最后出队时刻、可行 H 集合、无损所需
  最小队列容量，以及完整逐拍回放。
- **手动试配**（`POST /api/trial`）：自行指定 (L, H)，输出同样的指标与回放，
  丢帧时红行标注首次丢帧拍。
- **无解场景**：
  - 容量不足：用「无限队列」诊断出无损所需的最小队列峰值，与当前容量对比，
    失败回放到首次丢帧为止并解释在途帧为何无法撤回；
  - `R=0`：队列只进不出，稳态提前终止并说明帧永远无法排空。
- 逐拍回放列：到达信号、上游状态、新帧、可发/发出/滞留、链路在途、到达帧、
  入队前占用、丢帧、入队后占用、出队、出队后占用、本拍发出信号及到达拍。

## 用 Docker Compose 启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

容器内用 gunicorn 跑 `app.web:app`（2 worker），端口映射 `8000:8000`。

## 本地开发（无 Docker 时）

```bash
python3 -m venv --without-pip .venv        # 若系统缺 ensurepip，先 bootstrap pip
.venv/bin/python get-pip.py                # 视环境而定
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python run.py                    # 或 .venv/bin/gunicorn -b 0.0.0.0:8000 app.web:app
```

## 测试

```bash
.venv/bin/python -m pytest tests/          # 16 个仿真/HTTP 单元测试
node tests/dom_harness.js                  # 前端内联脚本的 DOM 桩测试（无需浏览器）
```

## 输入约束

| 参数 | 范围 |
| --- | --- |
| 队列容量 C | 1 – 5000 帧 |
| 每拍发送上限 S | 1 – 100000 |
| 每拍出队上限 R | 0 – 100000（0 表示只进不出） |
| 单程延迟 D | ≥ 1 拍 |
| 到达序列 | 最多 200 拍，逗号分隔的非负整数，不能全 0 |

## 目录结构

```
app/
  simulator.py        # 离散拍仿真核心 + 水线搜索
  web.py              # Flask 路由与入参校验
  templates/index.html# 单页前端（原生 JS，无外部 CDN）
tests/
  test_simulator.py   # pytest：手算基准、无解诊断、HTTP 接口
  dom_harness.js      # Node DOM 桩：页面脚本事件/渲染测试
run.py                # 本地开发入口
Dockerfile / docker-compose.yml / requirements.txt / .dockerignore
```
