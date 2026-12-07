HaoOS操作系统
开源-免费-可商用-可二次开发-二开可闭源
x86/arm/riscv
haoos系统采用c和汇编语言编写，非Linux，是一个真正的从零开发的操作系统。

当前项目暂未开源，之所以暂时没有开源主要有一下几点考量，第一当前系统不完美不完善，不会有很多人使用，第二开源后我短时间没有办法审核那么多代码，后续一定会开源的。

# HaoOS 自研说明与系统实现原理

**文档版本**：1.1  
**对应代码**：`haoos3.0` 工作树，x86-64 主线，另有 x86-32 / ARMv7 / RISC-V 64 构建  
**日期**：2026-12-07  

写这份文档的原因很直接：只要一个操作系统能开机、能进桌面，就会有人问“是不是套了 Linux”“是不是拿 GRUB 改的”“驱动是不是从别的项目抄的”。这些问题不该靠口头解释，所以把代码摊开，按“引导器—内核—驱动—用户态”的顺序讲一遍，再把第三方数据单独列出来。看完之后，哪些是自己写的、哪些是拿来的，应该能自己判断。

> 先说明本文的口径。我们说的“自研”，是指**引导器、内核、驱动、系统服务、用户态程序的源代码由本项目自己编写**。UEFI、ACPI、PCIe、TCP/IP、TLS 这类公共规范不算“第三方代码”。字体、根证书、媒体码表等数据在第 2.4 节单独列出，不混进“代码自研”里。把边界说清楚，比喊一句“100% 自研”更有用。

---

## 目录

- 0. 结论
- 1. 代码规模与工程构成
- 2. 自研证据链
- 3. 启动链：从固件到内核
- 4. 内核工作原理
- 5. 驱动工作原理
- 6. 怎么复现和审计
- 7. 已知边界与后续工作
- 8. 附录

---

## 0. 结论

HaoOS 3.0 是一套从引导器开始写的操作系统，不是套壳，也不是在 Linux 内核外面包一层桌面。

具体说：

- **引导器是自己写的**。UEFI 链是 `boot/uefi/loader.c`，BIOS 链是 `boot/bios/stage1.s`、`stage2.s`，两条链最后都进 `boot/boot64.s`。没有使用 GRUB、syslinux、ISOLINUX 或 mboot.c32。注：最开始的版本使用的是isolinux引导器，他的作用仅仅是拉起内核，但是你们都不相信，于是我连夜开发了自己的系统引导器。
- **内核是自己写的**。从 GDT/IDT、分页、物理内存管理、调度器、系统调用，到 VFS、FAT32/ext2、TCP/IP、TLS、HTTP、SSH，都在 `kernel/` 里。
- **驱动是自己写的**。PCI/PCIe、VGA/VBE、PS/2、USB（UHCI/OHCI/EHCI/xHCI）、IDE/ATAPI/AHCI/NVMe、AC'97/HDA、RTL8139/RTL8168/E1000、TPM 2.0 等，都是按寄存器手册和规范一行行写的，没有链接第三方驱动源码。
- **用户态也是自己写的**。`userland/` 下的显示服务、桌面、文件管理器、编辑器、浏览器、终端、设置、计算器等，都是本仓库源码；没有塞 busybox、没有塞现成的桌面环境。
- **第三方成分是“数据、工具、运行环境”**，不是内核或驱动代码。具体清单见 2.4，包含 GNU Unifont、思源黑体/Noto Sans SC、FFmpeg 的 AAC 码表、minimp3 的 MP3 表、Mozilla 根证书等。它们都标了来源和许可证，且不改变“代码自研”这个事实。图片音频素材等均都是本仓库的，没有使用任何外部资源。

一句话：**代码是我们自己写的；数据是合规拿来的；硬件验证主要跑在 QEMU 上。** 这三件事分开说，才经得起追问。

---

## 1. 代码规模与工程构成

先看体量。统计范围是 `boot/`、`kernel/`、`arch/`、`userland/`、`include/`、`mods/` 下的 `.c`、`.h`、`.s`、`.S`、`.asm`、`.ld` 文件，不含 `img/` 下的位图数据和 `build/` 下的中间产物。

|     目录     |  文件数  | 行数        | 作用 |
|  -   -   -   |  - - - :|  -  -  -   :| --- |
| `boot/`      | 8       | 5,428       | HaoBoot UEFI / BIOS 两条引导链、长模式入口 |
| `kernel/`    | 252     | 217,957     | 内核、驱动、文件系统、网络、GUI、系统服务 |
| `arch/`      | 44      | 6,219       | x86 / ARM / RISC-V 架构相关代码 |
| `userland/`  | 86      | 56,592      | 显示服务、桌面应用、用户态库、测试程序 |
| `include/`   | 224     | 32,835      | 内核与用户态头文件 |
| `mods/`      | 3       | 117         | 可加载模块示例 |
| **合计**     | **617** | **319,148** | 含生成表；去掉生成表约 30.6 万行 |

其中：

- `kernel/` 下的 `.c` 文件约 **216,234 行**；
- `kernel/drivers/` 与 `kernel/usb/` 下的驱动 `.c` 文件共 **36 个**，约 **17,893 行**；
- 生成的数据表（AAC 码表、MP3 表、H.264 表、字体、输入法词库、GBK 映射）单独放在 `img/`、`kernel/web/` 和 `include/kernel/`，不参与上面的“手写代码”判断。

语言构成很单一：**C + 汇编 + Python 工具**。没有 C++，没有 Rust，没有引入任何脚本运行时作为系统底座。内核是 freestanding 的，链接时只带 `-lgcc`，没有 libc。

构建工具链是：

- `x86_64-elf-gcc` 15.2.0（交叉编译器）
- `nasm`
- `x86_64-elf-ld`
- `arm-none-eabi-gcc`（ARMv7 目标；只在该目标构建时需要）
- `riscv-none-elf-gcc`（RISC-V 64 目标；同上）
- Python 3（打包 ISO、生成表、签名、启动器与测试模拟：`start.py` 和 `tools/`）
- QEMU + OVMF/SeaBIOS（运行环境）

构建日志里能直接看到链接行，所有 `.o` 都来自本仓库，最后只追加了 `-lgcc`。这不是“看起来像自研”，而是链接层面就没有别的库可挂。

---

## 2. 自研证据链

### 2.1 源码层面

第一，**没有第三方版权头**。在 `boot/`、`kernel/`、`arch/`、`userland/`、`include/` 里搜索 `Copyright`、`SPDX`、`GPL`、`MIT License`、`BSD` 等字样，除了项目自己的 `(c) 2024-2026`，没有别家版权声明。驱动文件的开头不是许可证，而是“这个寄存器为什么这么写”“这个 DMA 地址为什么必须转物理地址”这类实现说明。

第二，**引导链完整且可读**。`boot/uefi/loader.c` 是按 UEFI 规范自己实现的图形菜单、FAT ESP 读取、ISO9660 定位、ELF 段加载；`boot/bios/stage1.s` 和 `stage2.s` 自己做 El Torito、ISO9660 遍历、E820、VBE 和 ELF 加载；两条链最后都走 `boot/boot64.s`，所以内核只有一条初始化路径。`include/kernel/haoboot.h` 里的 HBAP 记录也是自己定义的版本化结构。

第三，**没有把别人的系统塞进来**。没有 Linux 内核，没有 GRUB，没有 syslinux/ISOLINUX，没有 busybox/toybox，没有 musl/newlib/glibc，没有 lwIP，没有 mbedTLS/OpenSSL，没有现成的桌面环境。源码里能搜到这些名字的地方，基本是注释里说“我们不用它”或者 `build/` 下不参与编译的参考材料。

第四，**用户态程序也是源码**。`userland/displayd/` 是显示服务，`userland/gui/` 是桌面应用，`userland/linux/` 和 `userland/windows/` 是用来验证 ABI 翻译层的测试程序，不是从别的系统拷来的二进制。

### 2.2 构建层面

- 内核用 `-ffreestanding -mcmodel=kernel -mno-red-zone -fno-pic -fno-pie` 编译，明确不假设有 libc、不假设有用户态地址空间。
- 栈保护用的是自己的全局 canary（`kernel/stackcanary.c`），没有 TLS，也没有 libc 的 `__stack_chk_fail`。
- 链接行里只有 `-lgcc`。`-lgcc` 是编译器自带的整数除法/64 位运算辅助函数，不是操作系统库。
- ISO 不是 `grub-mkrescue` 做的，是 `tools/make_iso.py` 自己拼的：自己写 FAT ESP、自己调 `pycdlib` 写 ISO9660、自己把 HaoBoot 放进 `/EFI/BOOT/BOOTX64.EFI`。`pycdlib` 只是“把文件写成 ISO9660”的库，不提供引导逻辑。
- 因为这台机器的 binutils 没有 PE/COFF 目标，`tools/make_efi.py` 自己把 ELF 转成 PE32+，包括段布局、RVA、基址重定位表。这不是拿 `objcopy` 凑出来的，是按 PE 规范写的。
- 生成表（AAC/MP3/H.264/字体/词库）都带生成脚本，脚本和产物都在仓库里，构建时不需要联网。

### 2.3 运行层面

真正跑起来时，串口日志能证明引导链和内核是自己的。下面是从 `build/qemu_boot.log` 里节选的：

```text
HaoBoot 1.1 - HaoOS UEFI boot manager
  config       /BOOT/HAOBOOT.CFG
  menu         2 entries, timeout 3 s
  setting mode 1920x1080 (was 1280x800)
  booting      HaoOS 3.0
  kernel       /BOOT/HAOOS.BIN  39237256 bytes at sector 73
  kernel base  0x0000000002000000  span 59339700 bytes
  framebuffer  0x0000000080000000  1920x1080
  memory map   100 firmware regions
  leaving boot services

HaoOS 3.0 Server Edition
Boot chain: HaoBoot UEFI 1.1
Boot entry: 0 "HaoOS 3.0"  options: normal
HaoBoot:    protocol 1.1, features 0x1F, flags 0xF5
==============================================================

[ 1/34] Initializing GDT... OK
[ 2/34] Initializing IDT... OK
...
[22b/34] Verifying Kernel Integrity...
OK (0537d2102c8ecacfeaba5959a350d28ee09eb2a704d141c6ee6a91efe93ca4d2)
```

注意几件事：引导器自己打印 `HaoBoot 1.1`，内核自己打印 `Boot chain: HaoBoot UEFI 1.1` 和 HBAP 版本，完整性校验是内核启动后自己算的 SHA-256，并写进 TPM 的 PCR10。这不是“外面套一层”，是引导器和内核两边都在自报家门。

### 2.4 第三方数据与参考材料（边界声明）

这部分必须写清楚，否则“完全自研”四个字会被误读。HaoOS 的**代码**是自研的，但镜像里确实包含一些第三方**数据**，以及仓库里有一些**不参与编译的参考材料**。

**会进入镜像的第三方数据：**

| 数据 | 位置 | 来源 / 许可证 |
|---|---|---|
| 16x16 中文字形 | `img/cjk16.c` | GNU Unifont（GPLv2+，带字体嵌入例外） |
| 系统字体、锁屏数字、示例字体 | `img/hfont_system.c`、`img/clock_digits.c`、`img/font_samples.c` | 思源黑体 / Noto Sans SC（SIL OFL 1.1） |
| 拼音输入法词库 | `img/ime_dict.c` | pypinyin（MIT）、jieba（MIT）、GNU Unihan |
| AAC 码本、缩放因子带 | `kernel/web/aac_tables.c` | FFmpeg `libavcodec/aactab.c`（LGPL-2.1+），只取数值表 |
| MP3 Huffman / 缩放因子带 | `kernel/web/mp3_tables.c` | minimp3（CC0），只取数值表 |
| H.264 CAVLC/CABAC 表 | `include/kernel/h264_tables.h`、`h264_cabac_tables.h` | ITU-T H.264 规范表，经 `build/ref` 的 FFmpeg/OpenH264 副本转写 |
| HTTPS 根证书 | `kernel/web/http.c` 的根证书存储 | Mozilla CA 列表（certifi 的 `cacert.pem`） |
| 苹果 OUI 表 | `include/kernel/apple_oui.h`、`bt_apple_oui.h` | IEEE MA-L 注册表 |

这些数据的共同点是：它们是**标准码表、字形、证书或注册表数据**，不是可执行代码，也不包含驱动或内核逻辑。对应的生成脚本都在 `tools/` 下，产物已提交，构建时不联网。

**不参与编译的参考材料：**

- `build/ref/`：FFmpeg 的 H.264 源码、OpenH264 的部分源码，用来对照 CABAC/CAVLC 表和调试像素。
- `build/rfc/`：libvpx 的 VP8 参考实现（dixie），用于 WebP/VP8 的对照。
- `build/libwebp_ref/`：libwebp 的参考代码，用于 VP8L 的对照。
- `build/mp3ref/minimp3.h`：minimp3 参考头文件。
- `build/_aacdec.c`、`build/_aactab.c`：FFmpeg 的 AAC 参考源码。
- `tools/font/unifont.hex`、`tools/font/Unihan.zip`：字体和 Unihan 原始数据。

这些东西为什么放在仓库里？因为生成表的时候需要机器可读的原文，避免几百个数字靠手抄。它们不会被 `Makefile` 编译，也不会进 ISO。审计时如果看到 `build/ref` 里有 FFmpeg 文件，先看链接行——它不在链接行里。

**如果“完全自研”的定义是连字体、根证书、编译器都不能用第三方，那任何操作系统都做不到。** 我们的口径是：**代码自己写，数据合规用，边界写清楚。** 这也是这份文档存在的意义。

### 2.5 证据速查

| 主张 | 证据 | 怎么复核 |
|---|---|---|
| 引导器自研 | `boot/uefi/loader.c`、`boot/bios/stage1.s`、`stage2.s`、`boot/boot64.s` | 读源码；启动日志出现 `HaoBoot 1.1` |
| 内核自研 | `kernel/` 下 252 个源文件、约 21.8 万行 | 看链接行，全是本仓库 `.o` |
| 驱动自研 | 36 个驱动 `.c`，文件头是实现说明而非许可证 | 搜版权头；读 `kernel/drivers/` |
| 无 libc、无第三方运行库 | `-ffreestanding`，链接只追加 `-lgcc` | `make -n ARCH=64 iso` |
| 用户态自研 | `userland/` 下 86 个源文件、约 5.7 万行 | 读 `userland/displayd/`、`userland/gui/` |
| 第三方只有数据/工具 | 2.4 节的表 | 查 `img/`、`tools/`、`build/ref/` |

---

## 3. 启动链：从固件到内核

### 3.1 UEFI 链

机器加电后先跑主板固件（QEMU 下是 OVMF/EDK2）。固件按 UEFI 规范找到 ISO 里的 `/EFI/BOOT/BOOTX64.EFI`，也就是 HaoBoot。

HaoBoot 做的事很具体：

1. 用固件的 `SimpleFileSystem` 打开 FAT ESP，读 `/BOOT/HAOBOOT.CFG`；
2. 用 `GraphicsOutputProtocol` 设置图形模式，画菜单、显示固件版本和内存；
3. 用 `BlockIo` 按 256 KiB 一块读 ISO9660，找到 `/BOOT/HAOOS.BIN`；
4. 解析 ELF64 的 `PT_LOAD` 段，做范围检查，按 LMA 铺到内存，只清零每个段尾部的 BSS；
5. 填 HBAP 记录（菜单项、选项、内核范围、内存图、framebuffer、ACPI/SMBIOS、loader 特性）；
6. 调 `ExitBootServices`，跳进 `boot/boot64.s`。

HaoBoot 不用 GRUB，也不用 syslinux。它的菜单、配置格式、ELF 加载、错误页、倒计时都是自己实现的。

### 3.2 BIOS 链

BIOS 链是两段 El Torito：

- `stage1.s` 从光盘启动，读 `stage2`；
- `stage2.s` 自己走 ISO9660 目录、解析 `HAOBOOT.CFG`、画引导菜单、找内核文件、解析 ELF32/ELF64、读 E820、设 VBE、把内核搬到 1 MB 以上；
- 最后同样进 `boot/boot64.s`。

BIOS 菜单和 UEFI 菜单是同一套视觉：深色渐变、标题块、每项一张卡片、顶部倒计时线、底部状态栏；字体直接复用内核的 8x16 位图（`boot/bios/font8x16.inc` 由 `include/kernel/console_font.h` 生成），所以两条链的字符完全一致。draw 走 unreal mode 的 `FS` 段（4 GiB 上限），像素是 32 bpp 的线性 framebuffer，因此不需要在 16 位实模式里拼 bank。

菜单只接受 32 bpp、带 LFB 位的 VBE 模式（上限 1280x1024）；找不到就退回原来的 80x25 文本菜单，所以老机器/怪异 VGA BIOS 不会因此开不了机。

两个只在 QEMU 的 SeaVGABIOS 上踩到的坑，写在代码注释里：SetMode 之后再发 4F01 查询，会把显示悄悄退回文本模式（framebuffer 还在写，但不上屏）；而模式已生效时再发 4F00，会原样返回 AX 不动。所以 `ui_begin` 只用扫描阶段保存的模式信息，`vbe_setup` 在菜单已上屏时复用 `ui_begin` 拿到的 VBE 控制块，不再重复问一次。

BIOS 链存在的意义是：有些机器/虚拟机没有 UEFI，或者需要验证传统启动路径。两条链共用同一个内核文件，所以内核侧只有一条初始化路径。

### 3.3 长模式与分页

`boot/boot64.s` 负责：

- 建临时页表，打开 PAE 和长模式；
- 设置段寄存器、栈；
- 跳到高地址的 `kernel_main`。

内核链接在 `KERNEL_VMA`（高地址），但物理上加载在低地址。这个“虚拟地址 ≠ 物理地址”的事实，后面在所有 DMA 驱动里都会反复出现——给设备的地址必须走 `virt_to_phys()`，否则设备会去读一个不存在的地址。USB 驱动早期就栽在这上面，AHCI/NVMe 的注释里也专门写了这件事。

---

## 4. 内核工作原理

### 4.1 初始化顺序

`kernel_main()` 里的初始化是固定顺序的，日志会打印 `[ 1/34]` 到 `[34/34]`。顺序不是随便排的：

1. 控制台（VGA/串口）先起来，后面才能打印；
2. GDT、IDT、PIC、PIT、键盘；
3. VBE（如果引导器没给 framebuffer，就在这个时候问 VGA BIOS；再晚就不能调实模式中断了）；
4. CPU、MSR、TSC、NMI watchdog、APIC/IOAPIC、SIMD、拓扑、SMP；
5. 进程/线程/调度器/异常/栈保护/同步/日志/安全；
6. 物理内存、虚拟内存、KPTI、slab、文件系统；
7. ACPI、SMBIOS、HPET、PCI 扫描；
8. 鼠标、显示设备、音频；
9. IDE/ATAPI、NVMe、块设备扫描、卷/分区/文件系统挂载；
10. 网络设备、协议栈、socket、IPC；
11. 页错误、swap、ramdisk、procfs/devfs、tty、系统调用、ABI、服务、cron、ACL、RTC；
12. 用户态初始化，最后进桌面。

顺序错了会出什么事，代码里都有记录。比如 PIT 的 IRQ0 在 `timer_init()` 里打开，`apic_init()` 又把 8259 重新屏蔽了一遍，结果 tick 停在 11 左右，`net_poll()` 再也不跑——这个坑在 `kernel.c` 里用注释标了出来，后来在 PCI 扫描后重新 `irq_enable(0)` 才修好。

### 4.2 内存管理

- **物理内存**：`kernel/mm/pmm.c`，位图分配器，按页管理，带缓存，分配/释放是 O(1) 量级。
- **虚拟内存**：`kernel/mm/vmm64.c`，x86-64 四级页表，支持按页映射、取消映射、用户/内核权限、COW 之类的基础能力。
- **内核堆**：`kernel/mm/heap.c`，best-fit + 合并；另有 `kernel/slab.c` 做固定大小对象的 slab 缓存。
- **地址空间隔离**：`kernel/mm/kpti.c` 做 KPTI，用户态运行时内核页表被隔离；`pcid.c` 用 PCID 减少 TLB 冲刷。
- **换页**：`kernel/mm/swap.c`，把淘汰的 4 KB 页用 LZSS 压缩后写进交换槽，读回时解压。
- **页缓存**：`kernel/fs/pagecache.c`，文件读写走页缓存，脏页回写由 `blkdev_flush_all()` 兜底。锁 `g_pc_lock` 不跨文件系统调用，也不跨调用者内存拷贝：写穿（write-through）先持锁 pin 住目标帧，锁外用 `kmemcpy` 从调用者缓冲复制，再持锁更新有效长度/脏位并 unpin。这样即使复制触发缺页，缺页处理重入页缓存时也不会撞上自己持有的锁——单核上那会是一次永久自旋。
- **自旋锁与抢占**：`kernel/spinlock.c`。`spinlock_acquire()` 先 `preempt_disable()` 再自旋和 `xchg`，`spinlock_try_acquire()` 同样先关抢占、失败时回退；原子区从“决定拿锁”开始，而不是从“已经拿到”开始。旧顺序在两步之间留了一个时钟中断窗口：中断把刚拿到锁的任务切走，另一个已经持锁的任务再自旋就永远等不到它——单核上整机停住。锁内的“持有过久”告警、lockdep 的递归/顺序检查与 `preempt_count` 统计都保留。
- **madvise**：`SYS_MADVISE` 实现 `MADV_DONTNEED`/`MADV_FREE`，把私有映射的页立即还给分配器（下次访问重新缺页成零页）；共享映射不动，写回由 msync/munmap 负责。内存压力本身走水位线 + 压缩回收 + OOM reaper，并导出成 `/proc/pressure/memory`。
- **透明大页**：`kernel/mm/thp.c`。匿名、私有、非文件的映射在**整段落在同一个 VM 描述符内**的 2 MB 对齐窗口上，用一条 PDE.PS 叶子覆盖 512 个页；惰性缺页与 `SYS_MEM_MAP` 的预映射两条路径都走它。低 4 GB 的引导身份页只有在该窗口位于分配器管理的内存之上时才允许被替换（内核自己看 RAM 的视角不能丢）。KPTI 影子仍然只存 4 KB 叶子，窗口在 `kpti.c` 里展开、运行时由 `thp_sync_shadows()` 补齐。`fork`、`munmap`、`mprotect`、`MADV_DONTNEED`、换页回收和进程退出都会先把大页 split 回 4 KB 再按页处理——换页回收因此可以先 split 再淘汰，而不是把整块 2 MB 当成不可回收。统计由 `/proc/meminfo` 的 `AnonHugePages`/`HugePages_*` 和 shell 的 `thp` 命令导出。
- **内存整理（compaction）**：`kernel/mm/compact.c`。把“大部分空闲的 2 MB 块”里的私有 4 KB 页迁到别处，让整块重新可用于大页。只有引用计数为 1、非共享、非 COW、非可执行、非文件后端的页会被搬；搬之前先认领该块的空闲帧，保证新位置在块外；拷贝后重读 PTE，映射变了就放弃。**只在单核上执行**：多核时无法在不引入 stop-the-world 的前提下固定“哪些任务正在运行”，于是直接拒绝并计数，而不是冒险搬运行中任务的页。`compact` 命令和启动自检（`COMPACT`）都会报告扫描块数、搬迁页数与失败原因。
- **同页合并（KSM）**：`kernel/mm/ksm.c`。匿名、私有、非可执行、且只有一个页表项引用的用户页，如果字节相同，就只保留一帧：先把它设成只读 + COW（冻结），再哈希并逐字节比较，相同的映射改指向保留帧，引用计数转移，归零的帧还给分配器；KPTI 影子用 `kpti_sync_shadow_page()` 同步成同一物理页且不可写。写入走内核已有的 COW 缺页路径，语义与 fork 一致。扫描由空闲点的 `ksm_tick()` 驱动（2 s 限速、每次 256 页），默认关闭，`ksm on|off|scan|test` 控制；`MADV_MERGEABLE/UNMERGEABLE` 可按区域覆盖策略。合并只在双方任务都 `TASK_BLOCKED` 时执行，改写前重读两侧叶子，任何变化就放弃。**这条能力逼出了两处既有缺陷的修正**：`user_protect_page()` 原来会把 COW 叶子的写位直接打开，等于把共享帧变成可写别名；`swap_pte_mark()` 原来清掉 COW 位，冻结页换回后会变成“只读且非 COW”，写入会无限缺页。现在 COW 位优先于 `mprotect` 的写请求，并随交换槽一起保存。引用计数是一字节（上限 255），因此达到 240 的帧不再接受新映射。`/proc/meminfo` 的 `KsmPagesShared`/`KsmPagesSharing`/`KsmBytesSaved` 报告实时共享帧、多出来的映射和节省的字节数。

内存这块的原则很简单：**内核不能假设有 libc，也不能假设有无限栈。** 所以内核堆、slab、页缓存都是自己写的；栈保护用全局 canary；`kprintf` 也是自己的，连 `%02x` 都没有，驱动里格式化 MAC 地址都是手写的十六进制转换。

### 4.3 进程、线程与调度

- 任务控制块是 `task_t`/`pcb_t`，包含页表、寄存器上下文、优先级、时间片、文件描述符、信号、cgroup 等信息。
- 调度器在 `kernel/mc_scheduler.c`：**每个 CPU 一条运行队列**，按**调度类**分三层——实时类（`FIFO`/`RR`，走原来的 256 级优先级队列）、公平类（`NORMAL`/`BATCH`）、空闲类（`IDLE`，固定最低）。实时类永远优先于公平类，公平类永远优先于空闲类。
- 公平类内部不再按优先级排队，而是按 **vruntime（虚拟运行时间）**排序：每个 tick 按权重给运行中的任务记账（`vruntime += 1024×1024/weight`），运行队列永远把 CPU 交给 vruntime 最小的任务。优先级因此变成"CPU 份额权重"（默认 1024，范围 128–2048），而不是绝对名次；唤醒时会用队列的最小 vruntime 做钳位，避免长睡眠的任务醒来后独占 CPU。
- 抢占是**按延迟界**而非固定时间片：同权重任务的 vruntime 相差超过 2 ms 就发生唤醒抢占；实时任务到达时无条件抢占公平类任务；时间片仍保留，用于限制单次连续运行的时长（默认 20 tick，按优先级在 6–60 tick 之间缩放；`RR` 固定 10 tick，`IDLE`/`BATCH` 40 tick，`FIFO` 没有时间片）。
- 负载均衡每 100 tick 做一次，支持 CPU 亲和性和 NUMA 感知的队列选择。
- **每核时钟一致**：BSP 用 PIT（1000 Hz），AP 用各自的本地 APIC 定时器，但按 `timer_get_freq()` 装到同一频率——所有按 tick 记账的量（CPU 时间、时间片、实时配额窗口、压力采样）都以它为单位。AP 曾按 100 Hz 装表，导致 AP 上的记账和时间片粗 10 倍。频率标定也改成用 PIT 输入时钟做**有界、回绕安全**的测量：原来的忙等窗口会超过 16 位 PIT 计数器的一次回绕周期（约 55 ms），算出的频率每次开机都不可靠。
- **可验证性**：`schedbench` 让三个已知权重的任务共享一核，打印实测份额与理论份额并给出 PASS/FAIL；`schedtasks` 列出每个任务的类别、权重、vruntime 和 CPU 时间；`/proc/schedstat` 里还有调度延迟直方图。
- 上下文切换在 `kernel/isr64.s`，保存/恢复通用寄存器、段寄存器、CR3；SMP 启动走 `kernel/cpu/smp_trampoline.s`。
- **双跑竞态与 `on_cpu` 交接**：任务把自己标成 `TASK_BLOCKED` 到真正切走之间有一个窗口，另一颗核若在这段时间把它唤醒并入队，同一份内核栈就会被两颗核同时执行——这是多核下最隐蔽的一类损坏。现在 `task_t` 末尾增加 `on_cpu` / `wake_pending`：CPU 派发任务时置 `on_cpu`，由**切换后**在该核上运行的上下文在 `sched_finish_switch()` 里清除，而不是由已经离开的任务清除；`sched_wake_task()` 发现目标仍在 CPU 上时不入队，只记 `wake_pending`，由清除 `on_cpu` 的那颗核补入队。唤醒路径（sleeper 表、条件变量、futex）、负载均衡和迁移都走这一协议，负载均衡会跳过仍在交接窗口里的任务。决策表由 `sched_handoff_selftest()` 在启动自测里穷举，运行期计数（defer / deferred wakes / violations）从 `/proc/schedstat` 和 `schedstat` 命令读出；`violations` 必须为 0。
- 同步原语：自旋锁、信号量、futex、等待队列；IPC 有 pipe、共享内存、消息队列、eventfd/timerfd、inotify 文件变更通知。
- 信号：`kernel/signal.c`，支持信号处理函数、阻塞/未决集合、`SIGALRM` 等。

代码里还留着 `kernel/cpu/scheduler.c` 的 3 级 MLFQ 实现，但当前链接进内核、真正在跑的是 `kernel/mc_scheduler.c` 的 per-CPU 队列；README 里那句“3 priority queues”是旧描述。看链接行就知道哪个在里面。

#### 4.3.1 无滴答空闲（NO_HZ_IDLE）

- **问题**：PIT 每 1 ms 中断 BSP 一次，空闲时这一千次中断除了唤醒 CPU 什么也不做。
- **做法**（`kernel/drivers/timer.c`、`include/kernel/nohz.h`）：BSP 进入空闲点时，把 PIT 通道 0 从周期模式切成**一次性触发**（mode 0），窗口取"最近一个已知截止时间"与 20 ms 上限的较小值；到点或设备中断唤醒后，读 PIT 计数器得到实际经过的 tick，**一次性折算进 `tick_count`**、恢复周期模式，再跑一次完整的 tick 体。这样所有按 tick 计时的子系统看到的仍是单调的 1 ms 时钟。
- **已知截止时间**来自：调度器睡眠表、线程睡眠表、内核定时器（ktimer）、timerfd、`alarm()`，以及一个例外——USB 等时通道打开时 `usb_iso_busy()` 直接退出合并（它每个帧都要喂包）。`alarm()` 原来按 tick 自增计数，已改成绝对截止时间，否则被合并的窗口会让倒计时变慢。
- **记账**：被合并的 tick 计入 idle（`sched_account_idle_ticks()`），`/proc/stat` 的空闲时间不会因为窗口变长而变少。
- **观测**：`/proc/tickless` 输出 `entries / on_deadline / early_wakeups / skipped_ticks / max_window_armed`；启动自检新增 `NOHZ` 模块，校验窗口选择（含 tick 回绕和"已到期不武装"）的纯函数行为。
- **配套改动**：下半部线程原来每 1 ms 轮询一次，会把窗口钉在 1 ms；改成 8 ms 轮询（`kernel/bh.c`）。TCP 重传计时从"每次 net_poll 加一"改成 `timer_get_ticks()` 绝对毫秒，否则合并窗口会把 RTO 拉长数倍。这里刻意**没有**用"在任意 IRQ 里唤醒下半部任务"的方案：实测它会放大调度器"已唤醒但尚未切走"的双跑窗口，在 4 核启动应用时出现内核栈返回地址损坏；8 ms 轮询是稳定性与延迟的折中。
- **边界**：AP 的本地 APIC 定时器仍保持周期模式（停/启它要改每个 IRQ 的出口路径，风险大于收益）。空闲唤醒次数由最短的轮询者决定（bh 8 ms、kworker 10 ms）。
- **日志回写不得卡住 worker**：`logstore` 原先在数据盘挂载后把镜像写到 `/disk/System/system.log`；实测该文件第一次多簇追加时 `fs_write()` 可能不返回（另一次则短写），而回写跑在 kworker 里，于是内核定时器一起停摆。现在镜像固定写 tmpfs 的 `/system.log`，用 `/proc/tickless` 的 `next_event_in` 可以直接看到“最近截止时间在多久之后”，用来定位这类把窗口钉死的睡眠者。
- **worker 停摆的真正原因（已修复）**：不是调度器饿死，而是 kworker 被阻塞类 I/O 占住。
  - 光盘轮询里的 `TEST UNIT READY` / `READ CAPACITY` 用 200 万次端口读做超时；端口读在 TCG 下约 5 µs 一次，正好是 10 s 量级。轮询又跑在 kworker 里，于是 `ktimer` 的 FIRES 停住、空闲窗口无法武装。
  - 同类问题还在“设置保存”和“脏页回写”：它们都是 ktimer 回调，也会在 kworker 里做磁盘 I/O。
  - 处理：光盘/USB 热插拔、脏页回写、设置保存合并成一个独立的 **storage 服务任务**（5 s / 5 s / 2 s），阻塞多久都不影响定时器；ATAPI 的两个状态等待增加 1.5 s 墙钟上限（`ATA_WAIT_MS`）；密码服务的空闲轮询从 1 ms 放宽到 20 ms（它原来是一个 1 ms 睡眠者，直接把空闲窗口钉到 1 tick）；日志镜像固定在 tmpfs。
  - 结果：`ktimer` 的 FIRES 每秒递增，`/proc/tickless` 的 `entries/skipped_ticks` 持续增长；文本 shell 空闲时窗口约 2–6 tick（中断率约 370 Hz，不再是 1 kHz），桌面 `-smp 4` 连续 150 s 保持 75 fps，无 panic/页故障。
  - 这轮试过的“唤醒强制落到 AP”和“`on_cpu` 唤醒-切走交接”两种调度器改动都没有解决该问题，已回退；后来“双跑”竞态本身按 `on_cpu` 交接重新设计并落地（见 4.3 最后一条），但这两条尝试针对的是唤醒放置策略，与本次修复无关。

### 4.4 系统调用与 ABI

HaoOS 有三套进入内核的方式，都是自己实现的：

1. **原生 ABI**：`int 0x80`，调用号在 `rax`，参数在 `rbx/rcx/rdx/rsi/rdi`。用户态头文件在 `userland/lib/haoos_syscall.h`。
2. **Linux x86-64 ABI**：`syscall` 指令，调用号在 `rax`，参数在 `rdi/rsi/rdx/r10/r8/r9`。`kernel/abi_linux64.c` 里是一张翻译表，把 Linux 调用号翻译成 HaoOS 的实际实现，结构体也逐字段转换。
3. **Windows x86-64 ABI**：`syscall` 指令，服务号在 `eax`，参数在 `r10/rdx/r8/r9`，返回值是 `NTSTATUS`。`kernel/abi_win64.c` 自己定义了一套稳定的服务号，因为 Windows 的 ntdll 服务号本来就不公开、每个版本还会重排。

这三套 ABI 的共同点是：进入内核的硬件动作一样，契约不一样。** 所以翻译层不是“转发一下”，而是把调用号、寄存器约定、错误码、结构体布局都翻一遍。`userland/linux/hello_linux.s` 和 `userland/windows/hello_windows.s` 就是用来验证这件事的：前者是纯 Linux 调用，后者是手写的 PE 镜像，能跑通说明翻译层真的在工作，而不是碰巧。

### 4.5 文件系统与存储

- **VFS**：`kernel/fs/vfs.c`，统一 `file_t`、目录项、挂载点、文件操作。
- **FAT32**：`kernel/fs/fat32.c`，支持读/写/创建/删除、长文件名、簇链、FAT 表缓存。
- **ext2**：`kernel/ext2.c`，只读为主，够挂载 Linux 分区看文件。
- **ISO9660**：`kernel/fs/iso9660.c`，用于光盘。
- **内存文件系统**：`tmpfs`、`procfs`、`devfs`、`ramdisk`。
- **加密文件系统**：`kernel/fs/cryptfs.c`，AES-256-CBC 加密。
- **卷/分区**：`kernel/fs/volume.c`、`mbr.c`，扫描 MBR 分区、识别文件系统、自动挂载。
- **RAID**：`kernel/raid.c`，支持 RAID 0/1/5/6/10 的阵列创建与条带读写。
- **回收站/配额/搜索**：`recycler.c`、`quota.c`、`search.c`。
- **块设备层**：`kernel/blkdev.c` 把 IDE、SATA、NVMe、USB、光盘统一成一张 `blkdev_t` 列表，上层只按块读写。

#### 4.5.1 文件变更通知（inotify）

桌面程序不该靠“每 2 秒重扫一遍目录”来发现文件变化。`kernel/inotify.c` 提供的是现代内核里的另一半：**一个描述符订阅一个路径，VFS 在变更发生时把事件写进它的队列，`poll`/`select`/`epoll` 照样能等它**。

- **接口**：原生 `SYS_INOTIFY` 一个入口三个操作（创建实例、添加监视、移除监视）；Linux 兼容层接的是 `inotify_init`(253)、`inotify_init1`(294)、`inotify_add_watch`(254)、`inotify_rm_watch`(255)。事件位、记录布局（`wd/mask/cookie/len` + 名字）都与 Linux 一致。
- **主体**：8 个实例、每实例 64 条事件队列、全局 128 项监视表，一把自旋锁；监视按**绝对路径**保存。同一个实例对同一路径重复添加会更新掩码（`IN_MASK_ADD`）或直接替换，`IN_MASK_CREATE` 则报 `EEXIST`；`IN_ONLYDIR`、`IN_ONESHOT` 都实现了。
- **事件来源**：VFS 的十一个入口是唯一的汇合处——`fs_open`（打开/创建/截断）、`fs_write`、`fs_read`、`fs_close`、`fs_mkdir`、`fs_rmdir`、`fs_unlink`、`fs_rename`、`fs_truncate`、`fs_setperm`、`fs_setowner`。自事件是 `IN_OPEN`/`IN_CLOSE_WRITE`/`IN_CLOSE_NOWRITE`/`IN_MODIFY`/`IN_ATTRIB`/`IN_ACCESS`/`IN_DELETE_SELF`/`IN_MOVE_SELF`；目录项事件是 `IN_CREATE`/`IN_DELETE`/`IN_MOVED_FROM`/`IN_MOVED_TO`，目录额外带 `IN_ISDIR`，名字取路径最后一段。
- **改名**：成对的 `IN_MOVED_FROM`/`IN_MOVED_TO` 共享一个 cookie；监视正好在旧路径上时再补 `IN_MOVE_SELF`，并把监视路径改写成新名字；旧目录下的子监视整体迁移到新前缀，避免“文件还在，但再也收不到事件”。
- **队列与唤醒**：队列满时置溢出标志并计数，下一次读取在队列空时补一条 `wd=-1`、`IN_Q_OVERFLOW` 的记录；真正入队后调用 `io_ready_bump()`，阻塞在就绪总线上的 `poll`/`epoll` 立即被唤醒。`read()` 只返回完整记录，空队列返回 `EAGAIN`——和 eventfd 的语义一致。
- **没有监视者时零成本**：`inotify_active()` 只是一次计数器读取，十一个 VFS 钩子在无人监视时立即返回，不取锁、不分配。
- **可观测性**：`/proc/inotify` 输出实例、监视、入队、丢弃和读取计数；shell 的 `inotify [stats|test]` 打印同一组数字。自检在根文件系统建立后（`tmpfs_init()` 之后）立刻跑一次（早期自检模块此时只能像 FILEMETA 一样报 SKIP），在 `/tmp` 里走完整条链路（创建→写入→chmod→改名→删除→删目录），校验事件掩码、改名 cookie、`IN_IGNORED`、队列耗尽后的 `EAGAIN`，以及释放后计数归零。

存储驱动在后面第 5 节细讲。

#### 4.5.2 挂载级监控（fanotify）

inotify 一条监视管一个路径；fanotify 一条标记管一整棵子树。安全产品想要的是后者：在 `/` 或 `/disk` 上挂一条标记，之后整棵树下每个打开、写入、创建、改名都会送到同一个描述符，不用先把目录树枚举一遍、再给每个文件挂监视。

- **接口**：原生 `SYS_FANOTIFY` 一个入口两个操作（创建实例、添加/移除/清空标记）；Linux 兼容层接 `fanotify_init`(300) 和 `fanotify_mark`(301)。事件位和 24 字节的 `fanotify_event_metadata` 都是 Linux 的；本内核在元数据后追加对象的绝对路径（Linux 这里放的是 fd 或 file handle），`event_len` 把两者都算进去。
- **标记**：`FAN_MARK_MOUNT`/`FAN_MARK_FILESYSTEM` 让标记覆盖整棵子树，`FAN_MARK_FILE` 只匹配那个名字；`FAN_MARK_ONLYDIR`、`FAN_MARK_REMOVE`、`FAN_MARK_FLUSH` 都实现了。8 个实例、128 条标记、每实例 64 条事件队列，一把自旋锁。
- **事件**：`FAN_ACCESS`/`FAN_MODIFY`/`FAN_ATTRIB`/`FAN_OPEN`/`FAN_CLOSE_WRITE`/`FAN_CLOSE_NOWRITE`/`FAN_CREATE`/`FAN_DELETE`/`FAN_DELETE_SELF`/`FAN_MOVED_FROM`/`FAN_MOVED_TO`/`FAN_MOVE_SELF`；目录事件带 `FAN_ONDIR`，标记也要请求 `FAN_ONDIR` 才会收到。`FAN_MOVE_SELF`/`FAN_DELETE_SELF` 只投给正好在对象上的标记，不会把整棵树的改名都当成自事件。
- **改名**：子树标记跟着被改名的目录走（标记路径和它下面的标记一起改写），`FAN_MOVE_SELF` 的语义与文件事件一致。
- **没有监视者时零成本**：`fanotify_active()` 是一次标记计数读取，VFS 的钩子在无人标记时立即返回。
- **权限事件**：标记请求 `FAN_OPEN_PERM` 时，打开方在 `fs_open()` 里被阻塞；内核把事件里的 `fd` 字段当作一个唯一 id，daemon 读事件（按路径扫描）后通过 `write()` 回写 `fanotify_response_t { id, FAN_ALLOW|FAN_DENY }`，打开方被唤醒。裁决等待有上界（默认 5 秒），超时按放行处理并计数；`FANOTIFY_OP_TRUST` 把 daemon 自己标记为受信任务，它自己的打开不再走裁决，避免扫描器与自己的事件互相卡死。
- **可观测性**：`/proc/fanotify` 输出实例、标记、入队、丢弃、读取，以及权限事件/拒绝/超时计数；shell 的 `fanotify [stats|test]` 打印同一组数字；`tmpfs_init()` 之后的自检在临时目录上挂一条 mount 标记，走完整条链路并断言每条事件的掩码与路径；权限自检用 `ktimer` 在另一个上下文里投递裁决，验证“拒绝→打开失败、放行→打开成功、受信进程→跳过裁决”。
- **边界**：只支持 `FAN_OPEN_PERM`；`FAN_ACCESS_PERM`/`FAN_OPEN_EXEC_PERM` 被拒绝（没有对应的读/执行裁决路径）。事件里的 `fd` 在通知事件中恒为 -1，在权限事件中是裁决 id（不是文件描述符）。`FAN_REPORT_FID` 接受但不产生 fid，`FAN_OPEN_EXEC` 接受但不产生，`FAN_UNMOUNT` 不支持。权限裁决是“失败放行”：daemon 不在、队列满或超时都不会把系统锁死。

#### 4.5.3 系统剪贴板与历史（clipboard）

复制粘贴是最容易被用户先发现“缺了什么”的能力：在此之前每个 ring 3 窗口各自存一份字符串，编辑器里复制的文字贴不到终端里。`kernel/clipboard.c` 把这份状态放进内核，所有进程共用一条剪贴板，并且保留一小段历史。

- **数据结构**：10 条 × 16 KB 的静态条目池，一把自旋锁，**索引 0 就是当前剪贴板**——粘贴只读 `[0]`，历史就是它后面的编号。内容只有两种：`CLIP_KIND_TEXT`（编辑器/终端交换的纯文本）和 `CLIP_KIND_PATHS`（文件管理器的换行分隔绝对路径）。整个存储是静态的，所以开机自检在任何文件系统起来之前就能跑。
- **写入**：长度和类型先校验（空内容、越界、非法 kind 计入 `rejects` 并返回 `-EINVAL`/`-ENOSPC`）；与 `[0]` 完全相同的内容只做去重（`dedupes++`），不占第二个槽位；其余内容整体后移一位，写进 `[0]`，满 10 条时最老的一条被淘汰（`evictions++`）。每次可见内容变化都让 **generation** 自增，UI 靠它判断“要不要重画”，而不是反复比对内容。
- **读取**：`GET` 读当前内容，`GET_AT` 读指定历史；`cap` 小于条目长度一律返回 `-ENOSPC` 且不拷贝一个字节——静默截断会破坏一次粘贴。`META` 返回一行历史需要的字段（kind、字节数、写入者 pid、相对时间、generation），以及 **净化过的 64 字节预览**（控制字符折成空格），Win+V 面板直接拿它画一行。
- **历史操作**：`PROMOTE(i)` 把第 i 条换成当前剪贴板（被换下的那条回到第 i 个槽位，不丢）；`DELETE(i)` 只删这一条；`CLEAR` 清空全部。三个操作都在当前内容真的变化时自增 generation。
- **并发**：所有读写都过同一把自旋锁，且**内核不在锁内碰用户指针**：系统调用层先用 `user_range_ok()` 校验、`kmalloc` 暂存，锁只覆盖条目池的拷贝，写回用户缓冲在锁外完成，避免用户缺页时把中断路径卡住。
- **接口**：原生 `SYS_CLIPBOARD`（一个入口九个操作：set/get/info/count/meta/get_at/delete/clear/promote），用户态封装在 `userland/lib/haoos_syscall.h` 的 `hao_clip_*`。编辑器、终端（`Ctrl+Shift+C`/`Ctrl+Shift+V`）、文件管理器（路径复制/剪切/粘贴）用的都是这一份。
- **桌面面板**：`Win+V` 由 `userland/displayd` 画出历史卡片。打开时先用 `hao_clip_info` 比对 generation 与条目数，**只有变化才逐条读 `hao_clip_meta`**；卡片沿用快捷设置的缓存与 `dmg_near()` 增量重画，指针悬停只补回一小块。点击一行 = 提升并折叠，点击行内 `×` = 删除该条，标题右侧「Clear all」= 清空。Esc、截图、切桌面、应用抽屉、右键菜单都会让它折起来。
- **可观测性**：`/proc/clipboard` 输出深度、字节、generation 与 sets/gets/dedupes/evictions/rejects/clears 计数；shell 的 `clip [stats|list|get|set|clear|test]` 打印同一组数据；`clipboard_selftest()` 覆盖写入、读取、去重、历史顺序、提升、删除、清空、溢出淘汰与非法参数。

### 4.6 网络

网络栈是完整的，不是“能 ping 就行”：

- 链路层：Ethernet、ARP、netdev 抽象；
- 网络层：IPv4、IPv6、ICMP、路由、NAT、防火墙、桥接；
- 传输层：TCP、UDP、原始 socket、Unix domain socket；
- 应用层：DHCP 客户端/服务端、DNS、NTP、HTTP/WebSocket、TLS/X.509、SSH/SFTP、SMB/NFS/FTP/iSCSI；
- 其他：VPN、代理、端口管理、负载均衡、流量日志。

TLS 不是调 OpenSSL，是 `kernel/crypto.c` 里的原语 + `kernel/web/http.c` 里的 X.509/TLS 握手。密码学原语包括 SHA-1/256/384、HMAC、PBKDF2、AES-128/256、AES-CCM、AES-GCM、DH Group 14、X25519、ECDSA P-256 验签、RSA-2048、ChaCha20 DRBG、HKDF。根证书是 Mozilla 的 CA 列表，见 2.4。

### 4.7 图形与用户态

图形分两层：

- **内核层**：`kernel/drivers/graphics.c` 提供 framebuffer 抽象、像素/线/矩形/字体绘制；`kernel/gui*.c` 是内核态的窗口、桌面、图标、壁纸、锁屏、任务栏等。
- **用户态层**：`userland/displayd/` 是显示服务/合成器，窗口内容放在共享内存里，通过 `win_broker`/`display_broker` 的协议传递；输入事件走一个环形队列。`userland/gui/` 下是各个应用。

这样做的好处是：桌面、浏览器、终端这些大程序不占内核地址空间，崩了不会把内核带走；内核只保留 framebuffer、共享内存、事件队列这些必须由内核仲裁的东西。

浏览器/渲染引擎也在 `kernel/web/` 和用户态之间分工：HTML 解析、CSS 级联、布局、绘制、JS 解释器、Wasm 解释器都是自己写的，没有用 WebKit/Chromium/QuickJS。

桌面侧的“勿扰模式”“开机自启”和“全局快捷键”都不放在某个应用里，而是机器状态。勿扰是 `kernel/gui_state.c` 的一个全局位，`SHELL_CMD_STATUS` 把它带进 `shell_status_t.dnd`，合成器据此不再弹通知 toast，但通知本身照常进入历史；`Win+A` 和快捷设置的第五个磁贴是同一个开关，`kernel/persist.c` 把它和音量、壁纸一样写进 `/disk/Settings/system.cfg`。开机自启是一个位掩码（`SET_KEY_STARTUP_BASE`，5 个应用），设置页的“Startup apps”逐位写，合成器在桌面起来后从 `shell_status_t.startup` 读回，用 `SYS_SPAWN` 启动；内核不替桌面开窗口，只保存用户的选择。全局快捷键同样是位掩码（`SET_KEY_HOTKEY_BASE`，6 条壳内组合键）：置位表示归合成器，清零就把这个按键交还给前台应用，适合游戏接管 Win+1..4 这类场景；键位本身仍是合成器的，掩码只决定是否拦截。

显示服务从这一版起支持多面板。固件留下的面板是输出 0；`kernel/drivers/bochs_display.c` 再把 QEMU 的第二个显示函数（`1234:1111`、子类 `0x03:0x80`）通过它 MMIO BAR 里的 Bochs DISPI 块点亮，作为输出 1。`display_broker` 把输出表写进共享页（原点是画布坐标，主面板在左、扩展在右），并把第二帧缓冲映射到 `DISP_FB2_VA`。合成器仍以主面板尺寸维护 shell、任务栏和锁屏；扩展面板有自己的场景和背景，只重建与改动相交的矩形，并复用同一套 `client_paint()` 画窗框与客户区。窗口在画布坐标里移动，所以跨屏拖动就是继续往右走；新窗口在指针所在面板居中，最大化用该面板的工作区。`Win+P` 在扩展与镜像之间切换。热插拔由 broker 每 3 秒轮询总线 0..15 发现；新适配器的 BAR 尚未分配，内核在 32 位 PCI 空洞里给它一段窗口并打开上级根端口，然后重启合成器让它映射新面板（窗口本身由 win broker 保留）。

贴靠布局是合成器自己的窗口管理能力，不经过内核。`snap_zone_at()` 仍负责“拖到边缘”的即时预览（左右半屏、四角、顶部最大化）；新的卡片（`Win+Z`，或在最大化按钮上停留约 0.5 秒）列出四种工作区形状：左右两半、左宽右两叠、三等分列、四等分格。四种形状都以工作区百分比描述，缩略图与真实落点共用同一组数字，因此卡片上看到的形状就是窗口落到的形状；目标窗口在哪个显示器上，就按哪个显示器的工作区算。选中后不直接改几何，而是启动 `WANIM_SNAP`：每帧用 ease-out cubic 插值外框并重绘旧/新矩形，到达终点才把新尺寸交给 `real_resize()`，应用只重排一次；拖到边缘释放复用同一条路径。卡片本身沿用剪贴板/快速设置的浮层模式：从背景合成、缓存像素、只恢复被重绘拿走的部分，卡片矩形变化时对“旧 ∪ 新”矩形一起重绘。`Tab` 依次走 12 个分区、`Enter` 应用、数字 `1..4` 选布局，`Esc`、点击卡片外、切换桌面、截图或其它浮层都会收起它。

### 4.8 安全

- **密码学**：见 4.6，全部自己实现，TLS/SSH/加密文件系统共用。
- **TPM 2.0**：`kernel/tpm.c` 走 MMIO/TIS 寄存器；没有硬件 TPM 时，`kernel/tpm_sw.c` 提供一个软件 TPM，跑同一套握手。启动时把内核镜像的 SHA-256 写进 PCR10。
- **完整性**：`tools/gen_integrity.py` 生成内核摘要，启动时校验；模块有签名工具 `tools/modsign.py`。
- **隔离**：KPTI、PCID、SMEP/SMAP（CPU 支持时）、栈保护、沙箱/seccomp，以及系统调用入口对用户页访问的 SMAP 保护。
- **权限**：账户、ACL、审计、cgroup、rlimit；seccomp-lite 的系统调用位图随 fork/exec 一起继承，进程无法靠 spawn 子进程绕过。
- **缓解**：`kernel/mitigations.c` 针对 Spectre/Meltdown 一类问题做 CPU 缓解配置。

### 4.9 安全中心与状态化防火墙

安全能力不是只存在于内核里，桌面侧现在有两个完整的 ring 3 应用；它们都通过自己的系统调用门进入内核，内核不做界面，应用也不直接改网络状态。

**HaoSafe 安全中心（`userland/gui/safe.c`，应用 id 24）**

- **真实文件扫描**：`hg_listdir` / `hg_open_file` 递归读取文件，单文件最多读取 1 MB，匹配内置特征库，并运行启发式规则（双扩展名、脚本中的 `rm -rf`/管道下载、反弹 Shell、挖矿/键盘记录等关键字）。
- **隔离区**：命中的文件通过 `hg_rename` 或“复制 + 删除”移入 `/tmp/.haosafe/q`，清单写入 `/tmp/.haosafe/q.txt`；恢复与永久删除都走同一份清单。
- **实时防护**：由内核的 fanotify 挂载级事件驱动，而不是每 2 秒重扫目录。服务（没有服务时是窗口自己）在 `/tmp` 和 `/disk` 上各挂一条 `FAN_MARK_MOUNT` 标记，整棵树下任何文件的新建、改名落点、写入和 `FAN_CLOSE_WRITE` 都会送到同一个描述符；新文件在写入落定约 300 ms 后扫描，已挂监视的文件在写入方关闭时立即扫描。15 秒的兜底扫描只负责发现标记建立前就存在的文件，以及标记表/队列异常时遗漏的文件。服务空闲时 `poll()` 睡在 fanotify 描述符上，有事件立刻醒来，安静时仍按 1 秒写心跳。内核没有 fanotify（或标记失败）时退回 inotify 的目录 + 每文件监视；再没有 inotify 时仍保留原轮询路径。默认自动隔离，并发出桌面通知。
- **打开裁决（`FAN_OPEN_PERM`）**：后台服务再建一个权限实例，先 `TRUST` 自己，再在 `/tmp`、`/disk` 上挂 `FAN_OPEN_PERM`。被实时扫描判定过的路径记在 32 条内存表里，之后任何进程打开命中路径都会由服务回 `FAN_DENY`，内核让 `fs_open()` 返回失败；其余一律 `FAN_ALLOW`。服务本身与隔离区、内核日志路径不受影响；窗口模式不建权限标记，服务退出后标记随描述符释放，打开恢复自由。裁决走 `poll()` 的两个描述符，全盘扫描期间也先排空权限事件，避免打开方等满 5 秒超时。
- **挂载根标记**：`fs_stat()` 描述不了 FAT 挂载根（`/disk` 的 stat 不带目录属性），`fanotify_mark()` 因此先看 `fs_is_mount()`，把挂载根当目录接受，`/disk` 上的通知与权限标记才真正建立。
- **界面**：浅色简约风格，顶栏、概览主视觉、扫描选项、空状态和“关于”卡片统一使用 `img/safe.png`（内核以 `gui_app_icon_alpha` 按尺寸渲染，应用按尺寸缓存并合成）。
- **可验证性**：设置页可以生成 EICAR 测试文件；`tools/gui_eicar_test.py` 通过 QEMU 监视器驱动真实桌面（截屏定位光标、`mouse_move` 1:1、点击 Launchpad → HaoSafe → 设置 → 生成 EICAR），再从内核日志断言“创建 → 移入 `/tmp/.haosafe/q/`”，实测拦截与隔离成功并弹出桌面通知。隔离后 `/tmp/.haosafe/q.txt` 变化，窗口的 `manifest_sync()` 每秒比对清单并重读，已打开的隔离区页与概览计数即时更新；威胁页、隔离区、恢复/删除路径都能打开。

**HaoSafe 防火墙（`userland/gui/firewall.c`，应用 id 25）**

- **数据面在内核**：`kernel/net.c` 在 `net_tx_ip()` 把 IPv4 数据报交给 VPN/网卡之前做 `FW_DIR_OUT` 检查，在 `net_rx_ip()` 进入 TCP/UDP/ICMP 之前做 `FW_DIR_IN` 检查；回环流量不经过策略。
- **规则**：方向（入站/出站/双向）、协议（任意/TCP/UDP/ICMP）、源/目的 IP 与掩码、端口范围、动作（允许/阻止/拒绝/记录），首条命中生效，未命中走默认策略。
- **状态化**：`kernel/net/firewall.c` 维护 1024 条连接跟踪；放行的连接会把反向四元组也放行，避免为每个临时端口再写规则；5 分钟无流量后回收。
- **日志与统计**：被阻止的数据包进入 64 条环形日志，包含时间、方向、协议、源/目的地址与端口；窗口的“日志”页读的就是这份环形缓冲。
- **权限**：配置写入需要 `CAP_NET_ADMIN`，只有 `app_caps_for("firewall")` 的 spawn 信封持有；读操作对所有应用开放。
- **持久化**：规则/默认策略/状态化开关优先写 `/disk/Settings/firewall.cfg`，没有数据盘时退回 `/tmp/.haosafe/firewall.cfg`。`firewall_load_policy()` 在内核启动、用户目录建好之后读取同一份文件并应用，因此机器从第一包起就处于上次保存的过滤策略下，不必等桌面或防火墙窗口启动。
- **规则编辑**：规则页点击行即可编辑；`FW_OP_REPLACE_RULE` 在原位置替换，保留它在有序规则表中的优先级，地址/掩码等表单未覆盖的字段也不会被清掉。
- **拦截提醒**：窗口轮询计数与环形日志，新拦截达到阈值时发一条桌面通知（5 秒节流），端口扫描不会刷屏。
- **开机自启**：`userland/lib/haoos_autostart.h` 定义共享策略文件 `/disk/Settings/autostart.cfg`（无数据盘时 `/tmp/.haosafe/autostart.cfg`）。桌面合成器在第一帧之后读取它并启动 `safe` / `firewall`；两个应用的“设置”页都有“开机自启”开关，写回同一个文件。文件缺失或键缺失时默认开启，因此全新机器开箱即受保护。
- **入口与图标**：开始菜单固定磁贴（第 9 个）、应用抽屉和任务栏；图标来自 `img/firewall.png`，由 `img/convert_icons.py` 转成 `img/firewall_icon_argb32.c`（ARGB32，128×128），内核 `gui_icon.c` 按尺寸缩放渲染。应用页面内的顶栏、主视觉、设置页和空状态通过 `SYS_APP_ICON` 取回同一份位图作为 logo，不再使用程序绘制的盾牌。`SYS_APP_ICON` 是给普通应用的窄门：只返回一个应用的图标；桌面布局仍只经 `SYS_SHELL` 交给显示服务。
- **输入校验与原子保存**：内核在新增/替换规则时拒绝越界的动作、协议、方向和反向端口范围（`start > end`）；窗口保存策略先写 `firewall.cfg.tmp` 再 `hg_rename` 覆盖正式文件，掉电或写入中断不会留下半份策略。
- **实测**：一键加固后默认入站阻止、出站允许并自动加入 DHCP 放行；从宿主机访问转发端口 2222 时，日志记录并阻止了 `10.0.2.2:54740 -> 10.0.2.15:22`，计数同步增加。

---

## 5. 驱动工作原理

### 5.1 驱动模型：注册表，不是通用驱动框架

HaoOS 没有 Linux 那种 `bus_type`/`device_driver` 匹配模型，也没有设备树。它用的是更直接的办法：

1. 启动时按固定顺序调用各驱动的 `*_init()`；
2. 驱动自己去 PCI 总线或固定端口找设备；
3. 找到后初始化硬件，把操作函数注册进某个子系统；
4. 上层只认子系统接口，不认芯片型号。

几个主要的注册表：

- **网络**：`netdev_t`，`send/recv/get_mac/check_link`，见 `include/kernel/netdev.h`。
- **块设备**：`blkdev_t`，统一 IDE/SATA/NVMe/USB/光盘，见 `include/kernel/blkdev.h`。
- **USB**：`usb_hci_ops_t`，UHCI/OHCI/EHCI/xHCI 都注册同一套控制/批量/中断/等时回调，见 `include/kernel/usb/usb_core.h`。
- **音频**：`audio` 层，AC'97 和 HDA 都往上注册端点。
- **字符设备**：`chrdev` 注册表，串口、tty、输入等。

这不是“框架不完整”，而是有意的取舍：OS 的驱动数量还没到需要通用匹配器的程度，固定顺序 + 注册表更小、更容易调试。代价是热插拔要靠 `blkdev_rescan()`/`netdev_poll_all()` 这类轮询补上。

### 5.2 资源：PCI、BAR、MMIO/PIO、IRQ、DMA

**PCI/PCIe**：

- 配置空间走两条路：老式 `0xCF8/0xCFC` 端口，或 ACPI MCFG 给出的 ECAM 内存映射。
- 扫描 bus 0–255、dev 0–31、func 0–7，读 vendor/device/class、header type、BAR、capability。
- BAR 解码支持 32 位和 64 位；64 位 BAR 的高半部分在下一个 BAR 槽，不能当成独立 BAR 读——这个坑在 `pci.c` 的注释里写得很清楚。
- PCIe capability 里读链路速率/宽度。

**MMIO/PIO**：

- 端口 I/O 用 `inb/outb/inw/outw/inl/outl`；
- MMIO 用 `volatile` 指针读写；
- 统一封装在 `include/kernel/hal/arch_io.h`，换架构时只改这一层。

**中断**：

- PIC 先重映射到 32–47；
- 有 APIC 就切 APIC/IOAPIC，IRQ 走重定向表；
- 驱动用 `irq_install_handler()` 挂处理函数。
- 没有实现 MSI/MSI-X。这不是遗漏，是当前驱动大多采用轮询，中断线只用于键盘、鼠标、PIT 这类传统设备。

**DMA**：

- 内核链接在高地址，所以所有给设备的地址都走 `virt_to_phys()`；
- 静态缓冲区按页对齐，避免跨页；
- 老式 ISA DMA（软驱）自己写 8237 控制器：地址寄存器、计数寄存器、页寄存器、掩码/模式。

### 5.3 中断还是轮询

这是 HaoOS 驱动的一个明显特点：**需要低延迟的输入用中断；块设备、有线网卡和 USB 控制器在硬件支持时用 MSI/MSI-X，没有能力时退回轮询；音频、串口仍是轮询，HID 报告仍由 tick 取。**

- 用中断的：PIT（IRQ0）、PS/2 键盘（IRQ1）、PS/2 鼠标（IRQ12）。
- 用消息中断的：AHCI/SATA、NVMe、Intel e1000/e1000e、Realtek RTL8168/8169、xHCI。函数有 MSI/MSI-X 能力时，完成事件走 `kernel/drivers/msi.c` 分配的向量（默认 0x60–0x6F）；能力缺失时中断使能保持清零，回到原来的轮询。RTL8139 本身没有 MSI 能力，仍走轮询。
- 用轮询的：串口、HDA、AC'97、RTL8139、USB HID/等时传输（xHCI 的事件中断会提前结束等待，HID 报告仍由 tick 取）。

中断现在是两段式。硬中断处理函数只做必须当场做的事——读状态寄存器、清中断、`bh_schedule()`；真正的工作放在 `kernel/bh.c` 注册的下半部里，由 `bh` 服务线程在任务上下文执行（可以睡眠、可以拿锁）。网卡收包走的就是这条路：e1000/RTL8168 的中断只应答并把 `e1000-rx`/`rtl8168-rx` 标脏，`net_poll()` 由线程跑。调度侧只有一次原子 OR，所以 `bh_schedule()` 在任何中断上下文都能调用；重复标脏不会丢工作，只会合并成一次执行。`bh` 命令列出每个下半部的运行次数。

网络整段（收包 `net_rx_poll()` + 协议定时器 `net_proto_poll()`）现在都在 `net` 下半部里跑，PIT 只剩一次 `bh_schedule()`。能做到这一点，前提是先把 ARP 解析和 ping 的等待从忙等改成可睡眠等待（`sched_sleep_ms(1)`）：最初直接把整个 `net_poll()` 延后时，回复在自旋期间被饿死，ping 全部 `send failed`；改成睡眠后下半部线程才有机会处理回复。中断上下文里调用这两条路径时仍走自旋（检查 EFLAGS.IF），因为那里不能调度。worker 起来之前（DHCP 初始化阶段）由 tick 内联调用。

MSI-X 还支持一次申请多个向量，同一个驱动可以拿多条：NVMe 把 admin 队列和 I/O 队列分开（`nvme#0/nvme#1`）；e1000e 在双队列型号上把两个收包队列、发送完成、链路/溢出分成四条（`e1000#0/1/2/3`），单队列型号仍是三条（`e1000#0/1/2`），去向由 IVAR 表项决定；xHCI 按 interrupter 拆成四条，设备槽位按 `si % N` 轮转。e1000e 的 IVAR 是五个 nibble：RXQ0、RXQ1、TXQ0、TXQ1、最后一个才是 OTHER（链路变化/收包溢出）。前四项都写对、唯独漏掉第五项时，收发包照常，链路中断却一条也不会来——这个坑是靠逐个核对 nibble 定位的。

向量本身也有归属 CPU。MSI-X 表项的消息地址里带目标本地 APIC 编号，`msi_request_multi()` 按序把第 i 条向量分配给第 i 个在线 CPU，所以四条向量分别落在 0/1/2/3 号核上，而不是全部排队由 BSP 应答；只有一个 CPU 在线（或 AP 还没起来）时，全部回落到编程这条能力的那颗核，和以前完全一致。每条向量的归属会写进 `msi` 命令的输出，启动日志里也有一行 `MSI:   cpu 0 1 2 3`。

xHCI 有两处容易踩的细节：目标 interrupter 写在每个传输 TRB 的 **status 双字 bits 31:22**（不是 control 双字，写错就全部落回 0 号）；每个 interrupter 的 ERST 必须 64 字节对齐，否则只有 0 号能工作。MSI（非 X）只有一对 address/data，多向量请求会自动降级为单向量。`msi` 命令列出每条向量的归属、机制和目的 CPU。

原因不复杂：

- 这些设备的完成事件本来就适合“提交后等一个状态位”，轮询实现更小；
- 中断处理里不能做重活；HaoOS 原先没有通用的下半部机制，现在 `kernel/bh.c` 补上了这一层，网卡已经开始用它，其余驱动还在直接处理；
- 轮询可以设超时，设备卡死时返回错误，而不是把内核挂在一个永远不来的中断上。

代价是 CPU 占用和延迟。网络仍有 PIT tick 里的 `net_poll()` 兜底，USB HID 在 tick 里取报告，NVMe 在命令里等完成位。有 MSI/MSI-X 的设备现在都把中断接上了：AHCI 的 `PxCI`、NVMe 的相位位仍是权威完成条件；e1000/RTL8168 的硬中断只应答并调度下半部，收包由 `bh` 线程执行；中断丢了也只是退化成轮询，不会卡死。对当前这个阶段的系统够用，但不是最终形态。

### 5.4 各类驱动怎么写的

#### 5.4.1 显示

- **VGA 文本**：直接写 `0xB8000`，操作 CRTC/序列器/图形控制器寄存器；支持滚动、光标、颜色。
- **VGA 模式 13h**：`graphics.c` 里写 VGA 寄存器序列，设 320x200x256 调色板。
- **VBE**：`vesa.c` + `vesa_rm.asm`。内核在长模式，不能直接调 `int 10h`，所以写了一个 trampoline：长模式 → 32 位保护模式 → 实模式 → `int 10h` → 回到长模式。这个调用必须在启动早期、单线程时做，晚了就不安全。
- **framebuffer 抽象**：`gfx_init_framebuffer()` 记录地址、宽高、pitch、bpp；上层画像素/线/矩形/字体。
- **VMware SVGA II**：`vmware_svga.c`。BAR0 是寄存器窗口（先写索引，再在 +1 读写值），BAR1 是 VRAM，BAR2 是命令 FIFO。驱动协商接口 ID、发布 FIFO 环、设 32bpp 模式，然后用 `SVGA_CMD_RECT_FILL`/`RECT_COPY` 做 2D 加速。
- **NVIDIA**：`nvidia_gpu.c` 读 `PMC_BOOT_0` 识别芯片，映射 BAR 和 VRAM，把 VRAM 当绘制表面；`nvidia_2d.c` 目前**没有启用 2D 引擎**，只保留了 pushbuffer/channel/RAMHT/RAMFC 的框架和方法号占位，实际绘制走 CPU 写显存。原因写在文件头：2D 方法号猜错不会报错，会去编程一个无关引擎，所以宁可先不启用。
- **EDID**：`display_info.c` 从显示控制器 MMIO 窗口读 EDID，校验头 `00 FF FF FF FF FF FF 00` 和 checksum，解析厂商、产品码、数字/模拟链路、原生时序、刷新率范围。

#### 5.4.2 输入

- **PS/2 键盘**：8042 控制器，IRQ1，扫描码 → 键事件/ASCII，支持扩展码、Shift/Ctrl/Alt/Win、Caps/Num/Scroll、F1–F12、方向键、LED。
- **PS/2 鼠标**：IRQ12，三字节包，解析左右键、位移、滚轮。
- **USB HID**：USB 键盘没有自己的中断线，只有中断端点；驱动在 tick 里轮询端点，解析 boot protocol 报告，再交给 `keyboard.c`。鼠标/触摸板同理；多点触摸面板的报告会进 `touch.c` 的手势层（点按、长按、拖动、双指滚动）。
- **触摸**：`touch.c` 把手势翻译成鼠标事件，桌面不需要知道下面是 PS/2、USB 还是触摸屏。

#### 5.4.3 时间

- **PIT**：1000 Hz，IRQ0，tick 里做调度记账、watchdog、网络轮询、USB HID 轮询、定时器到期。
- **HPET**：ACPI 找到 HPET 表后映射寄存器，用它的晶体重新校准 TSC。
- **TSC**：启动时先用 PIT 粗校准，再用 HPET 精校准；之后微秒级计时走 TSC。
- **RTC**：CMOS 0x70/0x71，读秒/分/时/日/月/年，处理 BCD 和 12/24 小时模式。

#### 5.4.4 存储

- **IDE/ATA**：`ide.c`，PIO 读写，IDENTIFY 拿容量，支持 LBA28/LBA48；轮询 BSY/DRQ。
- **ATAPI**：`atapi.c`，12 字节命令包，读光盘。
- **AHCI**：`ahci.c`。BAR5 是 ABAR，端口寄存器在 `0x100 + port*0x80`；命令是内存里的结构：32 字节命令头 + Register FIS + ATAPI 包 + PRDT 散列表；DMA 地址必须物理地址；驱动轮询 `PxCI` 等完成。
- **NVMe**：`nvme.c`。BAR0 寄存器，先建 admin 队列对（AQA/ASQ/ACQ），再通过 admin 命令建 I/O 队列对；提交命令写 submission queue + 敲 doorbell，完成看 completion queue 的 phase bit；数据用 PRP 列表。
- **软驱**：`floppy.c` + `dma.c`，8272 FDC 命令 + 8237 DMA 通道。
- **USB 存储**：`usb_msc.c`，Bulk-Only Transport + SCSI 命令集。
- **块设备层**：`blkdev.c` 把以上统一成 `blkdev_t`，上层按块读写，不关心底层是 PATA、SATA、NVMe 还是 U 盘。

#### 5.4.5 USB

四代控制器都写了：

- **UHCI**（USB 1.1）：帧列表 + 队列头/传输描述符；
- **OHCI**（USB 1.1）：ED/TD 列表；
- **EHCI**（USB 2.0）：异步/周期队列；
- **xHCI**（USB 3.0）：命令环、事件环、每个端点的传输环、Device Context、DCBAA。

`usb_core.c` 做枚举：复位端口、读设备描述符、配置描述符、接口/端点描述符、字符串描述符，然后按类匹配 HID/MSC/音频。所有给控制器的地址都走 `virt_to_phys()`；早期 UHCI 传输全失败，就是因为忘了这一步。

#### 5.4.6 音频

- **AC'97**：`ac97.c`，PCI 总线主 DMA，缓冲区描述符列表（BDL），PCM 输出；轮询当前索引。
- **HDA**：`hda.c`，CORB/RIRB 命令环把 verb 发给 codec，codec 是一棵 widget 树；音频是 stream descriptor + BDL；驱动轮询 LPIB。HDA 的错误很安静：CORB 基地址写错不会报错，只是环永远不动，所以代码里对每个等待都设了超时。
- **音频层**：`audio.c` 把 AC'97/HDA/USB 音频统一成端点列表，上层只选“扬声器/麦克风”。输出侧现在带一个软件混音器：每个打开输出的进程拿到自己的 32 KB 环和 0–100 的增益，采样率与设备不同时在写入路径上做线性重采样，`audio-mix` 服务每 4 ms 把各路乘增益后相加、限幅，再交给后端唯一的设备环。对播放器来说接口没变（open/write/played/close），仍然是一个流；变化在下面——两个程序可以同时出声，设置页的“Volume mixer”按 pid 调每一路的音量。`played` 用设备自己的播放位置并以实际经过时间封顶，避免控制器把整环都走完时提前判定“播完”而截断启动音。文本 shell 的 `mixer list/set/test` 是同一套控制面，其中 `mixer test` 用 8000 的常数音验证 100%→8000、50%→4000。

#### 5.4.7 网络

- **RTL8139**：端口 I/O，RX 环 8 KiB，4 个 TX 描述符；短帧要手工补到 60 字节，否则真机会丢 ARP/TCP ACK。
- **RTL8168/8169**：MMIO + 描述符环。
- **E1000**：MMIO + TX/RX 描述符环，支持 82540EM、82545EM、82541GI、82547GI、82572EI、82573L、82574L、82571EB。82574L/82571EB/80003ES2LAN 这类双队列型号会同时开两套 RX 环（`RDBAL/RDLEN/RDT` 与队列 1 的对应寄存器）、RSS 重定向表与扩展描述符格式：RETA 的 128 个桶按 0/1 交替，MRQC 打开 IPv4/TCP-IPv4 哈希，`e1000_recv` 在两个环之间轮转取包，两个队列各有一条 MSI-X 向量。扩展描述符的回写会覆盖缓冲区地址字，所以每次回收描述符都要重写地址再交还硬件。其余型号（含 82573L）保持单环 + 传统描述符。
- **发送路径的并发**：`net_tx_ip()` 的 1514 字节帧缓冲和 IP id 是全局共享的，旧实现只关本核中断来“保护”它——那只挡住本核重入。多核下任务（命令行 ping）和下半部（TCP ACK）会同时进来，现在改成“关中断 + 自旋锁”，因为锁在中断路径里也要拿。
- **收包错误与恢复**：三个有线驱动都先看描述符/状态字的错误位，把 CRC、对齐、runt、FIFO 溢出帧丢掉再交给协议栈；坏帧同样要回收描述符，否则环形队列会停在那一项上。e1000 在轮询里读 `ICR` 的 RXO 并重挂整个接收环（控制器自己不会恢复），发送描述符未完成时做有界等待而不是立刻丢帧；RTL8168 把 `RES` 位和短于以太网头的帧按错误处理，发送前补到 60 字节；RTL8139 跳过 `RSR` 里的错误帧、把 `TUN` 记为发送错误，并在长度不可信时重启接收环。
- **统计**：e1000 读 `CRCERRS/RXERRC/MPC` 统计块，RTL8139 读 `MPC`，RTL8168 统计状态寄存器和接收描述符里的错误；协商速率/双工从 e1000 的 `STATUS` 和 RTL8168 的 `BMSR` 读出。
- **netdev**：每张网卡注册一个 `netdev_t`，协议栈只调 `send/recv`；默认路由由第一个注册的接口持有。每个接口维护自己的收发字节/帧计数和“未发出”计数，链路上电/掉线时写一行日志；驱动通过可选的 `get_hw_stats` 报告芯片侧错误和链路参数，`netdev` 命令按接口打印这些数字。
- **轮询**：`net_poll_all()` 在 PIT tick 里跑，收包、处理链路状态。

#### 5.4.8 无线

Wi-Fi 的 802.11/WPA2/CCMP 协议栈是自研的：`kernel/net/wifi/` 里有扫描、认证、关联、四次握手、CCMP 加解密。但**没有真实无线网卡驱动**：它把 802.11 帧塞进以太网 `0x88B5` 隧道，对端是宿主机上的 `tools/wifi_ap_sim.py`。所以协议栈是真的，射频是模拟的。

蓝牙同理：HCI、L2CAP、OBEX、AirDrop 风格的会话模式都是自研的，但 HCI 走 QEMU 的 COM3，对端是 `start.py` 里的 Python `BluetoothController`。没有真实 USB/PCIe 蓝牙控制器驱动。

这两块必须单独说明，不能算“真机可用”。

#### 5.4.9 平台与安全设备

- **ACPI**：`kernel/acpi.c` 解析 RSDP/RSDT/XSDT/FADT/MADT/MCFG/HPET 等表；AML 只实现了 `_Sx` 电源包所需的子集，不是完整 AML 解释器。
- **SMBIOS**：解析固件给的 SMBIOS 入口，读厂商/型号/内存信息。
- **电源管理**：`kernel/power/` 下电池、温度、风扇、电源策略。
- **TPM 2.0**：真实 TPM 走 MMIO/TIS 寄存器；没有硬件时用 `tpm_sw.c` 的软件 TPM，握手流程一致。
- **看门狗**：`watchdog.c` 用 8042 键盘控制器做超时复位。

### 5.5 驱动初始化顺序

顺序大致是：

```text
VGA/串口
  → GDT/IDT/PIC/PIT/键盘
  → VBE（可选）
  → CPU/MSR/TSC/NMI/APIC/SMP
  → 内存/调度/日志/安全
  → ACPI/SMBIOS/HPET
  → PCI 扫描
  → 鼠标/显示/音频
  → IDE/ATAPI/NVMe/块设备/卷/文件系统
  → 网卡/协议栈/socket
  → 页错误/swap/ramdisk/procfs/devfs/tty
  → 系统调用/ABI/服务/cron/ACL/RTC
  → 用户态
```

为什么这个顺序？举两个例子：

- PCI 扫描必须在 NVMe/网卡/GPU 之前，因为这些驱动要靠 `pci_find_dev()` 找设备；
- 块设备扫描必须在 VFS 挂载之前，因为卷层要问每个驱动“你有什么盘”。

### 5.6 驱动里的设计原则

写驱动时我们守了几条规矩，都是从坑里总结出来的：

1. **所有等待都要有超时。** 设备可能不在、可能卡死、可能是另一个型号；没有超时的 `while` 会把内核挂死。
2. **给设备的地址必须是物理地址。** 内核高地址链接，`virt_to_phys()` 不是可选项。
3. **不假设寄存器写进去就会生效。** HDA 的 CORB 基地址写错不会报错；NVMe 的 completion 要看 phase bit；AHCI 的 `PxCI` 要等清零。
4. **短帧要补、对齐要管。** RTL8139 不补 60 字节会在真机丢包；DMA 缓冲区跨页会让 PRDT 变复杂。
5. **能回退就回退。** NVIDIA 2D 引擎起不来就 CPU 写显存；VMware SVGA 命令超时就退回普通存储；VBE 失败就用引导器给的 framebuffer。
6. **不要猜方法号。** NVIDIA 2D 的方法号猜错会去编程别的引擎，所以宁可不启用。

---

## 6. 怎么复现和审计

### 6.1 从源码构建

前提：x86 目标需要 `x86_64-elf-gcc`、`nasm`、`python3`、`pycdlib`、QEMU、OVMF；ARM / RISC-V 目标另外需要 `arm-none-eabi-gcc` 与 `riscv-none-elf-gcc`。

```bash
make clean
make ARCH=64 iso          # x86-64：BIOS + UEFI 双引导 ISO
make ARCH=32 iso          # x86-32：BIOS ISO
make ARCH=arm FULL=1      # ARMv7 virt：进程模型 + 显示服务 + 桌面
make ARCH=riscv FULL=1    # RISC-V 64 virt：同上
```

x86 的产物是 `haoos.iso`（`ARCH=32` 只含 BIOS 链）。ARM / RISC-V 没有 x86 那套 ISO 引导器，`FULL=1` 直接产出内核 ELF——`buildarm-full/haoos-arm.elf`、`buildriscv-full/haoos-riscv.elf`，由 QEMU `-kernel` 启动。构建过程不需要联网；生成表已经提交在仓库里。

运行：

```bash
python start.py          # 无参数：打开图形启动器
python start.py --gui    # 同上，显式指定
python start.py --bios   # CLI：SeaBIOS + HaoBoot BIOS 链
python start.py --arch 32 --bios   # x86-32，停在文本 shell
python start.py --shell  # 停在文本 shell
```

图形启动器（`start.py` 内的 Tkinter 界面）提供平台与位数的组合选择：x86 为 64/32 位、UEFI 或 BIOS；ARM 固定 32 位、RISC-V 固定 64 位，两者都直接内核启动。界面上的“打包”“运行”“打包并运行”分别调用对应的 `make` 与 QEMU 命令；下方日志面板实时显示 make、QEMU 和内核串口输出，全部写入 `build/launcher_gui.log`，并可一键打开启动器日志或内核日志。带任何命令行参数时走原来的 CLI 路径；无参数才打开选择界面。

### 6.2 审计命令

```bash
# 1. 查第三方版权头（应该只有项目自己的 copyright）
grep -RInE "copyright|spdx|gpl|mit license|bsd" boot kernel arch userland include

# 2. 看链接行（应该只有本仓库的 .o 和 -lgcc）
make -n ARCH=64 iso

# 3. 看镜像里有哪些符号
x86_64-elf-nm build64/haoos.bin | head

# 4. 看 ISO 内容（应该只有 HaoBoot、内核、配置）
#    用 7-Zip、PowerISO 或 pycdlib 打开 haoos.iso，目录应只包含
#    /EFI/BOOT/BOOTX64.EFI、/BOOT/HAOOS.BIN、/BOOT/HAOBOOT.CFG

# 5. 看启动日志（应该出现 HaoBoot 1.1 和 34 步初始化）
python start.py --shell
```

### 6.3 预期结果

- 源码里没有第三方版权头；
- 链接行只有 `-lgcc`；
- 启动日志出现 `HaoBoot 1.1`、`Boot chain: HaoBoot UEFI 1.1`、`Boot entry: ...`、`[ 1/34]` 到 `[34/34]`；
- 完整性校验打印 SHA-256，并写 TPM PCR10；
- `--bios` 走 SeaBIOS，日志里 `Boot chain` 会变成 BIOS 链；
- `ARCH=32` 能完成打包并进入 `root@haoos:/#` 文本 shell（32 位暂无 ring 3 上下文切换，不进桌面）；
- `ARCH=arm FULL=1` / `ARCH=riscv FULL=1` 在 QEMU virt 下经 ramfb 与 virtio 键鼠进入图形桌面。

---

## 7. 已知边界与后续工作

把边界写出来，不是为了自谦，是为了让评审知道哪些能信、哪些还要验证。

1. **真机覆盖不足。** 驱动主要针对 QEMU 的 q35、RTL8139/RTL8168/E1000、AHCI/NVMe、xHCI、AC'97/HDA 等模型验证。真实笔记本/台式机的电源管理、EC、触摸板、指纹、摄像头等还没有系统验证。
2. **Wi-Fi/蓝牙是协议栈自研、传输模拟。** 真机上需要补真实无线网卡和蓝牙控制器驱动，才能算“可用”。
3. **NVIDIA 只做到“能显示”。** 不做 modesetting，2D 引擎未启用；显示时序沿用 UEFI GOP。AMD/Intel 显卡也只有基础 framebuffer。
4. **MSI/MSI-X 与线程化下半部已落地，向量拆分还不完整。** `kernel/drivers/msi.c` 解析 PCI 的 MSI/MSI-X 能力、从 0x60–0x6F 分配向量（`msi_request_multi()` 一次可以拿多个，MSI 降级为单向量）并按 MSI-X 优先编程；AHCI/SATA 走 MSI，NVMe、Intel e1000/e1000e、Realtek RTL8168/8169 和 xHCI 在能力可用时走 MSI-X/MSI，否则回退轮询（RTL8139 本身没有 MSI）。NVMe 已把 admin 队列和 I/O 队列拆到两个向量——Create I/O CQ 的 IEN 位必须置 1，否则 I/O 队列完全静默，看起来就像“只有 admin 队列有中断”。`kernel/bh.c` 提供线程化下半部：硬中断只应答并标脏，`bh` 服务线程在任务上下文跑注册函数，e1000/RTL8168 的收包和整个网络栈（收包 + 协议定时器）都已经移过去。e1000e 在双队列型号上把两个收包队列、发送完成、链路/溢出拆成四条向量（IVAR 的五个 nibble 依次是 RXQ0、RXQ1、TXQ0、TXQ1、OTHER，漏掉最后一个链路中断就一条也不来），单队列型号仍是三条；每条向量还会按序分配到不同的在线 CPU，而不是全部由 BSP 应答。RTL8168 仍单向量。xHCI 支持多 interrupter（本内核用到 4 个，槽位轮转，鼠标事件会落在 1 号），注意两个独立中断门（USBCMD.INTE 和 IMAN.IE）以及 IMAN 写入必须同时保留 IE。下一步是更细的队列拆分与真机验证。
5. **ARM/RISC-V 只到“能进桌面”。** `FULL=1` 构建在 QEMU virt 下已经能起进程模型、显示服务和桌面（ramfb 上屏、virtio 键鼠输入）；但 `arch/riscv/riscv_missing.c` 里存储、网络、Wi-Fi、蓝牙、SSH、账户、音频、风扇等仍是空实现，ARM 端口同样在补。x86-32 缺 ring 3 上下文切换，只能到文本 shell。
6. **兼容层依赖别人的契约。** Linux/Windows ABI 翻译层是自己写的，但运行的是别人生态的程序；它们能跑多少，取决于翻译表覆盖多少调用。
7. **第三方数据。** 见 2.4。字体、根证书、媒体码表都有许可证；如果要做商业发行，需要逐项复核许可证和署名要求。
8. **多 CPU 配置下仍有偶发崩溃，已把范围缩到上下文切换/KPTI。** 单 CPU 反复验证稳定。已经排除的：① 发送路径的静态帧缓冲原先只靠 `irq_save_flags()` 保护（多核上只挡本核重入），已改成「关中断 + 自旋锁」；② IDT 门被写坏——`irq` 现在会输出 `IDT gates: all intact`（`idt_check_gates()` 逐项校验选择子/类型/目标），故障前每次检查都完整；③ AP 被重复启动——在 trampoline 入口打了一个串口字节，整场运行恰好 3 个（三个 AP 各一次），崩溃前后没有第四个。启动自检里的 `heap: bad header … canary 0` 也不是损坏：那是 `heap_selftest()` 故意破坏块头、确认检查器能发现的负向用例。

    现在能拿到的最直接证据（`-smp 4` + `ping`，崩溃报告已经改成直接走串口、并打印符号化回溯）：

        *** CPU EXCEPTION 13: General Protection Fault ***
          err=0xFFFC rip=0x837223C6 cs=0x8 rflags=0x10046 rsp=0x845141C8

    `0xffffffff837223c6` 反汇编正好是 KPTI 中断**出口**的 `iretq`（前面依次是 `mov %gs:0x8,%rax; mov %rax,%cr3`、`mov %gs:0x20,%rax`、`swapgs`）。`err=0xFFFC` 是 iret 从栈上取回的坏选择子，说明**返回 ring 3 的 iret 帧已被写坏**；`rsp=0x845141C8` 不是任何一颗核的 iret 栈（`g_kpti_iret` 在 0xffffffff8451a180 起、每核一页），而落在了 `.bss.kpti_data` 的 per-CPU 记录附近。同一时刻 BSP 的 GDTR/IDT/TR 都正常，另外三颗核停在 idle（各自的栈也正常），CR2=0x800000000；更早一次故障的取指地址是 `0x100000000`——那正是实模式 IVT 里一个 qword 的形状（`offset:segment`）。

    把这两条放在一起，最像的解释是：**某个时刻 `gs` 不再指向本核的 `g_kpti_cpu[c]`**（`swapgs` 配平错位后 gs 变成 0，或指到了别的 per-CPU 结构），于是出口路径的 `[gs:KPTI_*]` 读到的 CR3 / `iret_top` / 帧来源全是低地址处的垃圾——`0x100000000` 和落在 per-CPU 记录里的 0x845141C8 都能这么解释。gs 为 0 时读的是低 1 MB（恒等映射，所以不会立刻缺页，只会静默取到 IVT 那样的数据），这也解释了为什么现场看起来毫无规律。下一步：在 `isr64.s` 的入口/出口两条路径上核对 `swapgs` 的配平（尤其是异常落在 swapgs 与 iretq 之间的窗口、以及嵌套中断从 ring 0 进入时不能再 swap 一次），并在 tick 里读一次 `[gs:self_cpu]` 与 `smp_get_current_cpu()` 对照，一旦发现 gs 不是本核就立刻报出来。

    AP 启动握手本身也顺手改成了符合规范的样子：INIT 之后等 10 ms 再发 SIPI（原来只有几微秒的 pause 循环，SIPI 可能在 AP 还没进入 wait-for-SIPI 时被丢掉），每个 AP 用 100 ms 的时间窗确认上线，**没上线就停下**而不是继续改写共享的 trampoline 槽位（旧代码超时后会覆盖槽位，慢一拍的 AP 就会拿到另一个 CPU 的 id/栈/GDT）。

    继续往下查，4 核启动复现出的直接死因不是 `gs`，而是**内核栈的生命周期**：任务在 `sched_thread_trampoline()` 里先把自己标成 zombie、清掉 `kernel_stack`，然后才切走；同一时刻 kworker 的 `task_reap_unclaimed_zombies()` 只检查了**本核**的 current 任务，另一个核上的 `waitpid` 也直接 `kfree`。栈被另一个上下文拿走后，`kprintf` 的局部变量就被覆盖成用户地址（实测 `CR2=0x3000000008`，RIP 落在 `console_lock` 的 `*acquired = 0`），再往后就是 0x701C 的野跳闸和 triple fault。现在：

    - `sched_task_is_current()` 跨所有 CPU 查当前任务；
    - 新增每 CPU 的 `g_switch_stack[]` 与 `sched_stack_in_use()`，覆盖“current 已经换人、但旧栈还在执行 `sched_switch_to`”的窗口；
    - 延迟栈列表同时记录 owner，回收时 owner 仍在本核/他核运行就不释放；
    - zombie 回收、`waitpid`、OOM 强拆在 free 前都问一遍 `sched_stack_in_use()`；
    - 线程层把全局 `g_current_thread` 改成每 CPU 一份，并给 `thread_reap`/`thread_gc`/进程退出收线程加“任一 CPU 仍在跑就不收”的闸门。

    实测：`-smp 4` 无盘启动后 GUI 合成正常；带数据盘启动运行 158 s 未再出现 triple fault/重启（改动前约 33 s 必现）。

    四核 + TCG + 数据盘下 displayd 偶发 “no first frame”，查下来不是服务本身的问题，而是**首帧被等待逻辑误判**。首帧要连做三张全屏表面（每张 8 MB 立即映射、逐页清零）再加字体落地；同一张 8 MB 映射在四核 TCG 带盘的环境里实测从 24 ms 到 6.4 s 不等——慢的不是工作本身，是别的 vCPU 和块设备同时在抢。于是任何固定期限都不合适：3 s 会把手慢的机器直接判成 “no GUI is available”，60 s 虽然是够长的，但真出问题时也要空等 60 s。

    现在改成**按进展计时**（`kernel/display_broker.c`，`DISP_STALL_TIMEOUT_MS = 15000`）：等待循环里同时看四个标记——服务任务的 `mmap_bytes`（每取一块表面就变化）、它的 `cg_cpu_ticks`（说明它还在执行，哪怕时间花在它发出去的一次系统调用里）、共享页里的 `state` 和 `frame_seq`；任意一个动了就把计时重置，四个都不动了才报 “no first frame”，并把已映射字节数、已用 tick 和停滞时长一起打出来。第二个标记是被实测逼出来的：只认字节和状态时，第一次跑仍然误报了一次 “stalled 15001 ms”——因为首帧里“把控制台字体落地到 /tmp/fonts”这一步是内核替服务做的一次系统调用，单次就占了 5.3 s（`[18086]` 建目录、`[23384]` 写完 Noto 字体），这段时间字节数不变、状态不变，但服务显然在工作。

    验证（`-smp 4` + 数据盘，`start.py --no-build --display none`）：单次拉起，`[display] service is composing` 出现在 [5908]，全程 “no first frame” 计数为 0、无重启；另一轮同样配置 [55424] 首帧、桌面持续 75 fps 合成。四个构建目标 `ARCH=64/32/arm/riscv` 均通过。顺带把 `start.py` 的“自动进桌面”判据从只看 `[display] present=` 改成 `service is composing` 或 `present=` 任一出现即算成功、等待上限放宽到 240 s（它原来 30 s 就下结论，于是桌面确实起来了还打印“未能自动进入桌面”并重复敲 `gui`）。

9. **inotify 按路径匹配，事件覆盖到打开/关闭。** HaoOS 的 VFS 没有硬链接，监视保存的是绝对路径，改名会显式迁移监视；但同一个文件经不同路径打开不会被识别成同一对象。目录上的监视只报告目录项的增删改移，文件内容的 `IN_MODIFY`/`IN_OPEN`/`IN_CLOSE_WRITE` 需要在该文件本身上再挂一条监视。`IN_UNMOUNT` 被接受但不产生事件（本内核的挂载点不产生卸载通知）。监视表全局 128 项、每实例事件队列 64 条，是当前桌面规模下的取舍；溢出会丢事件并补一条 `IN_Q_OVERFLOW`。

后续优先级很清楚：**多核长时间 soak（“双跑”交接已落地，见 4.3）→ 真机验证 → 真实无线/蓝牙 → 更细的队列拆分（xHCI 更多 interrupter、网卡 TX 多队列）→ NVIDIA/AMD 显示 → ARM/RISC-V 补齐。** 这些不是“能不能写”的问题，是“有没有硬件和时间验证”的问题。

---

## 8. 附录

### A. 目录结构

```text
haoos3.0/
├── boot/                 引导器
│   ├── uefi/loader.c     HaoBoot UEFI
│   ├── bios/stage1.s     El Torito stage 1
│   ├── bios/stage2.s     ISO9660 + ELF + E820 + VBE
│   └── boot64.s          长模式入口
├── kernel/
│   ├── drivers/          PCI、显示、输入、存储、音频、网卡
│   ├── usb/              UHCI/OHCI/EHCI/xHCI + HID/MSC/音频
│   ├── mm/               PMM、VMM、KPTI、swap
│   ├── fs/               VFS、FAT32、ext2、ISO9660、页缓存
│   ├── net/              ARP、IP、TCP、UDP、socket、Wi-Fi、蓝牙
│   ├── web/              HTML/CSS/JS/Wasm、HTTP、TLS
│   ├── gui*.c            内核态 GUI
│   └── ...               调度、信号、IPC、安全、ACPI
├── arch/                 x86 / ARM / RISC-V
├── userland/             显示服务、桌面应用、用户态库
├── include/              内核/用户态头文件
├── tools/                构建、打包、生成表、签名
├── img/                  字体、图标、壁纸、码表（数据）
└── start.py              图形/命令行启动器（多平台打包与运行，含 Wi-Fi/蓝牙模拟器）
```

### B. 驱动清单

| 类别 | 文件 |
|---|---|
| 总线 | `pci.c`、`acpi.c` |
| 显示 | `vga.c`、`graphics.c`、`vesa.c`、`vesa_rm.asm`、`vmware_svga.c`、`nvidia_gpu.c`、`nvidia_2d.c`、`gpu.c`、`display_info.c` |
| 输入 | `keyboard.c`、`mouse.c`、`touch.c`、`usb_hid.c` |
| 时间 | `timer.c`、`rtc.c`、`tsc.c` |
| 存储 | `ide.c`、`atapi.c`、`ahci.c`、`nvme.c`、`floppy.c`、`usb_msc.c`、`blkdev.c` |
| USB | `usb_core.c`、`usb_uhci.c`、`usb_ohci.c`、`usb_ehci.c`、`usb_xhci.c`、`usb_hub.c`、`usb_audio.c` |
| 音频 | `ac97.c`、`hda.c`、`audio.c` |
| 网络 | `rtl8139.c`、`rtl8168.c`、`e1000.c`、`netdev.c` |
| 平台 | `dma.c`、`watchdog.c`、`serial.c` |
| 安全 | `tpm.c`、`tpm_sw.c` |

### C. 启动日志节选

```text
HaoBoot 1.1 - HaoOS UEFI boot manager
  kernel       /BOOT/HAOOS.BIN  39237256 bytes at sector 73
  kernel base  0x0000000002000000  span 59339700 bytes
  framebuffer  0x0000000080000000  1920x1080

HaoOS 3.0 Server Edition
Boot chain: HaoBoot UEFI 1.1
Boot entry: 0 "HaoOS 3.0"  options: normal
HaoBoot:    protocol 1.1, features 0x1F, flags 0xF5

[ 1/34] Initializing GDT... OK
[ 2/34] Initializing IDT... OK
[ 3/34] Initializing PIC... OK
[ 4/34] Initializing Timer... OK
...
[22b/34] Verifying Kernel Integrity...
OK (0537d2102c8ecacfeaba5959a350d28ee09eb2a704d141c6ee6a91efe93ca4d2)
```

### D. 一句话总结

HaoOS 3.0 的代码是从引导器开始自己写的；第三方的东西是字体、证书、媒体码表和构建/运行工具，边界已经列清楚。它现在最需要的不是“证明自研”，而是**更多真机验证**——这两件事并不矛盾。

---

**声明**：本文中的代码规模、链接行为、启动日志均可在当前工作树中复核。第三方数据的许可证以其原始项目为准；商业发行前请逐项复核署名与分发要求。


