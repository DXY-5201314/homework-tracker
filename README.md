# 作业汇总看板（长江雨课堂 & 智慧树）

一个运行在 Windows 本地的桌面小软件：复用电脑自带的 **Microsoft Edge**（登录态仅保存在本地），自动汇总 **长江雨课堂** 和 **智慧树** 中所有未完成的作业、测验与考试，按截止时间排序展示，并支持一键导出 **Markdown / CSV / JSON**。

## 普通用户下载使用（无需安装 Python）

1. 前往本仓库右侧的 **Releases** 页面，下载最新版本的 **`HomeworkTracker-Windows-x64.zip`**。
2. 解压压缩包到任意目录（请保留整个文件夹在一起，不要只拖出 `.exe`）。
3. 双击 **`作业汇总看板.exe`** 即可启动独立桌面窗口：
   - 若出现 Windows SmartScreen「已保护你的电脑」提示（开源未签名程序的常见提示），点击「更多信息」→「仍要运行」即可。
   - **首次使用两步走**：
     1. 点击右上角 **「登录雨课堂」** 和 **「登录智慧树」**，在弹出的 Edge 窗口中扫码/手动完成滑块登录（会话持久保存在软件同级 `data/` 目录中）。
     2. 点击 **「一键同步全部未写作业」**，即可按截止时间排序查看全部待办。
   - 使用完毕后，可点击右上角 **「退出软件」** 关闭后台本地服务。

### 系统要求
- Windows 10 / 11（64 位）
- 已安装 Microsoft Edge（Windows 10/11 默认自带）或 Google Chrome

---

## 功能特点

- **双平台聚合**：同时支持长江雨课堂（`changjiang.yuketang.cn`，可在设置中改为本校域名）与智慧树（共享课 / 翻转课 / 校内课）。
- **紧迫度自动排序**：已逾期 / 24 小时内紧急 / 3 天内截止 / 后续作业一目了然，带实时倒计时。
- **筛选与标记**：支持按平台、类型（作业 / 测验 / 考试）、课程、关键词筛选，支持本地勾选标记完成。
- **多格式导出**：一键复制 Markdown 汇总、下载 Markdown、下载 Excel 友好的 UTF-8 BOM CSV。
- **零黑框桌面体验**：以独立应用窗口模式启动，无命令行黑窗。

---

## 开发者从源码运行 / 本地打包

环境要求：Python 3.10–3.13、[`uv`](https://docs.astral.sh/uv/)。

```powershell
# 安装依赖
uv sync

# （国内网络可选）使用清华镜像加速
# $env:UV_DEFAULT_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"
# uv sync

# 运行测试
uv run pytest -v

# 启动看板
uv run homework-tracker

# 仅在终端同步
uv run homework-tracker sync

# 打包绿色便携版 EXE 与 Release ZIP（输出在 dist/ 目录）
.\build.ps1
```

## 自动发布新版本（GitHub Actions）

仓库已内置 [`.github/workflows/release.yml`](.github/workflows/release.yml)。每次推送 `v*` 版本标签时，GitHub Actions 会自动在 `windows-latest` 上跑测试、打包 `HomeworkTracker-Windows-x64.zip` 并发布到 GitHub Releases：

```powershell
git tag v0.1.0
git push origin v0.1.0
```

## 常见问题

- **学校使用自定义雨课堂域名？** 点击看板右上角 **「设置」**，修改「长江雨课堂域名」（如 `https://xxx.yuketang.cn`）并保存。
- **同步时没识别出某门课的作业？** 每次同步都会在同级 `data/debug/` 下生成已脱敏（不含 Cookie/Token）的 `yuketang_raw.json` / `zhihuishu_raw.json`，提交 Issue 时附上脱敏后的字段结构即可快速适配。

## 隐私与安全

- 所有作业数据、浏览器登录态和配置均保存在本机 `data/` 目录中（已被 `.gitignore` 排除），不会上传到任何第三方服务器。
- 本地服务仅监听 `127.0.0.1`（本机回环地址）。
- 本软件不会尝试绕过任何验证码或登录风控，所有登录与验证均在可见的 Edge 窗口中由用户本人完成。

## License

[MIT](LICENSE)
