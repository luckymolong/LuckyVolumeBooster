# 第三方组件声明（THIRD PARTY NOTICES）

本仓库按原样再分发下列第三方组件，未做任何修改。

## Equalizer APO 1.4.2（APO 实现文件）

- 目录：`assets/apo/`，构建时随程序打包为内部资源
- 内含：`EqualizerAPO.dll`（Pre-Mix / Post-Mix APO）、`fftw3f.dll`、`sndfile.dll`、
  VC++ 运行库（`msvcp140*.dll` / `vcruntime140*.dll`）、`config/config.txt`、
  `config/example.txt`，共 10 个文件、约 6.2 MB
- 来源：官方发布包 `EqualizerAPO-x64-1.4.2.exe`
  https://sourceforge.net/projects/equalizerapo/files/1.4.2/
- 官方发布包 SHA-256：`7403be7427bbe1936a40dded082829b6e217fc4f5990fee5cba501f0ae055afa`
  （与 SourceForge 公布值一致；上述 DLL 均从该包原样提取，未修改）
- 许可证：GPL-2.0（Copyright (C) 2025 Peter Verbeek / Team Equalizer APO）

本程序**不包含任何安装向导 exe**。所有注册动作都由 `core/apo_embed.py` 里的
Python 代码用 `winreg` 直接完成：写两个 COM CLSID 的 `InprocServer32`、
`HKLM\SOFTWARE\EqualizerAPO` 的安装路径，以及播放设备 `FxProperties` 的
`,5` / `,7` 音效挂载；并保存原值以便一键还原。APO DLL 由 Windows 音频引擎
加载（这是 Windows APO 架构决定的），本程序随后直接写 `config.txt` 的 Preamp
行控制增益。

按 GPL-2.0 的要求，Equalizer APO 的源代码可在其官方项目主页获取：
https://sourceforge.net/projects/equalizerapo/
（GPL-2.0 第 3 条的「源码随二进制分发或提供书面获取承诺」，此处以上游公开
源码链接满足；如链接失效，可向本项目作者索取副本。）

## ffmpeg

- 来源：`imageio-ffmpeg` 随包附带的 Windows 构建（构建时复制到 `assets/ffmpeg.exe`）
- 许可证：LGPL-2.1（若采用 GPL 构建则为 GPL）；源码见 https://ffmpeg.org/download.html
- 本程序仅以独立子进程方式调用其命令行，未链接其库代码。
