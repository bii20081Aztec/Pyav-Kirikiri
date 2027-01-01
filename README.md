# Pyav-Kirikiri

一个用 PyAV + NumPy 写的视频播放器，自己平时折腾着玩的。  
名字里的 Kirikiri 算是致敬，FFmpeg 也是。
> ⚠️ 这不是 VLC 替代品。本项目用于展示 AI 辅助完成中大型 Python 工程的端到端能力，
> 而非追求播放性能、格式兼容性或生产级稳定性。
> 这项目大概率不会有什么商业软件想用。  
> 真要用的话，遵守 LGPL 就行。
> ## 项目性质

- **定位**：AI 辅助编程的能力展示 / 学习性项目
- **不是**：VLC、mpv、PotPlayer 的替代品
- **不追求**：全格式兼容、硬件加速、低延迟、生产级容错
- **追求**：把 解码 → 重采样 → 音频输出 → 视频渲染 → 音视频分流 → 打包 这条链路完整走通

如果你的需求是"稳定播放各种格式"，请直接用 VLC / mpv。
如果你的兴趣是"看 AI 如何从零搭一个播放器"，这个仓库就是给你看的。

## 为什么做这个

我长期以为"写一个播放器"是 20 年经验级别的事。做完这个项目后发现：
难的不是"能不能写"，而是"愿不愿意把 解码→重采样→输出→同步→打包 这条链路走完"。

AI 不能替代 20 年经验（VLC 的稳定性、兼容性、性能仍然需要人和时间），
但 AI 可以把"普通人做一个小工具"的门槛从"学三年"降到"知道自己要什么"。

这个项目的意义不是"又一个播放器"，而是验证一件事：
**一个好奇的普通人 + AI，能把一个曾经觉得"烧脑"的东西做出来，虽然不完美，但够自己用。**

## Features

- 视频播放
- 音频播放
- PyAV 解码
- NumPy 处理帧数据
- PortAudio音频播放
- QtPy提供GUI

## Requirements

- Python 3.12
- Windows 7/10/11 或 Linux

## Windows 7 兼容说明

虽然官方 Python 3.12 不支持 Windows 7，但本项目经过实测，可以在 Windows 7 SP1 上运行。

前提条件：
- 必须安装 VxKex（或类似的 Win7 扩展内核兼容层）
- 锁定 Python 3.12
- 使用兼容版本的 PyAV 和 NumPy
- 推荐使用 PyInstaller 打包发布

如果不使用 VxKex，Windows 7 下可能无法正常启动或解码。
Windows 下最稳，代码里有些路径没做跨平台适配。  
Linux 下也能跑，建议直接跑源码，成品限制比较多。

### 编译器 / 构建工具

项目本身是纯 Python，正常不需要额外 C/C++ 编译器。  
要打包的话需要：

- Python 3.12
- pip
- PyInstaller
- PyAV、NumPy，PortAudio，Qt

PyAV 正常装 wheel 即可，不需要自己编译 FFmpeg。  
只有装源码包时才需要 C 编译器：

如果需要减少体积请自行使用UPX打包。

- Windows：Visual Studio Build Tools（勾选“使用 C++ 的桌面开发”）
- Linux：`build-essential`（Debian/Ubuntu）
