# OCI Image Unpacker

离线排查容器文件缺失时，从交付镜像还原最终根文件系统的服务。
上传仅含单个 manifest 的 OCI Image Layout tar，当次请求返回还原后的 `rootfs.tar`。

## 快速开始（docker compose）

```bash
docker compose up --build
```

服务监听 <http://localhost:8000>，打开 <http://localhost:8000/docs>：

1. 先调 `GET /sample-image` 下载样例镜像 `sample-image.tar`（Swagger 里点 "Download file"）；
2. 再在 `POST /unpack` 里上传该 tar，响应即为 `rootfs.tar`。

命令行等价操作：

```bash
curl -OJ http://localhost:8000/sample-image          # 下载样例镜像
curl -F "file=@sample-image.tar" -OJ \
     http://localhost:8000/unpack                    # 得到 rootfs.tar
tar -tf rootfs.tar                                   # 查看还原结果
```

发版前核对启动链（可选）：

```bash
curl -F "file=@app-image.tar" -F "release=true" -OJ \
     http://localhost:8000/unpack                    # 通过才返回 rootfs.tar
# 也可用查询参数：POST /unpack?release=true
```

本地开发（不用 Docker）：

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
pytest                 # 运行测试
```

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/unpack` | 上传 OCI Image Layout tar（单 manifest），返回 `rootfs.tar`；任何校验/解包失败返回 400，不返回残缺文件系统。可选 `release=true`（查询参数或表单字段）启用发版启动链核对 |
| `GET` | `/sample-image` | 下载样例镜像（含删除、opaque、硬链接覆盖） |
| `GET` | `/healthz` | 健康检查 |

## 发版模式：启动链核对（`release=true`）

普通解包照旧；只有发版模式才会在还原完成后、生成/返回 `rootfs.tar`
**之前**核对启动链，失败当次不下载 rootfs。核对只读取最终根文件系统与
本次叠层过程中记下的实际删除记录，**不会重放镜像层**。

启动入口的选取与解析：

1. 取 config 中 `Entrypoint` 的首项；为空（缺省、空数组或首项为空串）时
   取 `Cmd` 的首项；
2. 含斜杠的相对路径按 `WorkingDir`（默认 `/`）拼接；不含斜杠的命令按
   镜像 `Env` 中的 `PATH` 查找（未设置时用 `/usr/bin:/bin`），取**第一个**
   有执行位的普通文件；
3. 在最终根文件系统内解析符号链接（绝对目标按 rootfs 根解释），核对
   执行位；
4. 支持 amd64（x86-64）ELF；脚本要求 shebang 用**绝对路径**指定解释器，
   解释器本身必须是可执行的 amd64 ELF；ELF 带 `PT_INTERP` 时也检查加载
   器（相对路径按 `WorkingDir` 解析），加载器同样解析链接并核对执行位；
5. 入口命令按 `PATH` 选中后，若其解释器/加载器缺失，**不会**改选后面的
   `PATH` 候选；解释器缺失也不改选。

失败时返回 400，响应体只含入口、异常路径和原因：

```json
{
  "detail": {
    "entry": "/app/start",
    "path": "/usr/bin/python3",
    "reason": "interpreter not found",
    "layer": 2,
    "marker": "usr/bin/.wh.python3"
  }
}
```

`layer` / `marker` 仅在解释器或加载器确实被本次叠层的 whiteout / opaque
删掉时出现：`layer` 为从 1 起算的层号，`marker` 为该层中的删除标记路径
（其他层的前导 `./`、重复斜杠会被归一化）。若标记实际没有删到任何条目
（例如目标本来就不存在），则不改归因；标记删掉的条目后来又被写回，也不
再归因于该标记。同一层内“先删除、后写回”仍按可用处理，后续层补回同样
恢复可用。核对对象是最终文件系统，不重放任何镜像层。

## 校验与还原语义

- **完整性校验**：index.json 引用的 manifest blob、manifest 引用的 config 与
  各 layer blob 都会核对**存在性、字节大小、SHA-256**；每个 layer 解压后
  （gzip 层先解压）再与 config 中 `rootfs.diff_ids` 逐一核对。层数与
  diff_ids 数量不一致、摘要不符、缺块、损坏，整次请求报错。
- **层格式**：支持未压缩层（`...layer.v1.tar`）与 gzip 层
  （`...layer.v1.tar+gzip`，含 docker 对应 mediaType）。
- **按清单层序还原**：普通文件、目录、符号链接、硬链接与权限位（含
  setuid/sgid/sticky）；目录权限与 mtime 在全部层应用完后统一设置，避免
  只读目录阻断同层/上层写入。
- **whiteout / opaque**：每层先扫描全部条目，把 `.wh.<name>` 与
  `.wh..wh..opq` 的删除动作**只作用于下层文件系统**，然后再写入本层新
  内容。因此删除标记在层内的位置（文件前/后）不会影响同层新增文件。
- **硬链接覆盖安全**：新文件先写临时文件再 `rename` 替换，绝不原地截断，
  所以覆盖硬链接的一端时，另一端保留原字节。输出 tar 中仍共享 inode 的
  硬链接会以硬链接条目保留。
- **路径安全**：条目路径拒绝绝对路径与 `..`；符号链接目标（绝对目标按
  rootfs 内解释）与硬链接目标经解析后必须落在隔离目录内，写入前再随
  符号链接逐层解析校验，任何逃逸都会让整次请求失败。
- **请求隔离**：每个请求使用独立临时目录，失败即清理，成功响应发送后
  清理；请求之间互不影响。
- **启动链核对**：仅 `release=true` 时启用，详见上一节；诊断只读最终
  rootfs 和本次的实际删除记录，不重放镜像层。

## 样例镜像内容

两层（第一层 gzip，第二层未压缩），用于验证上述语义：

- 下层文件 `app/config.txt`、`app/data/remove.txt` 被 whiteout 删除；
- `secret/` 被标记 opaque：下层的 `secret/token.txt` 消失，同层新增的
  `secret/public.txt` 保留；
- `app/data/rebuilt.txt` 在同层先写新内容、后出现其 whiteout —— 新内容
  必须保留；
- `bin/tool` 与 `bin/tool-link` 在下层是同一硬链接，上层只覆盖
  `bin/tool`（`tool-v2`），`bin/tool-link` 必须仍是 `tool-v1`；
- 相对符号链接 `bin/tool-alias -> tool` 与绝对符号链接
  `etc/motd-link -> /etc/motd`；
- 权限位：`bin/tool` 0755、`secret/` 0700。

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `UNPACK_WORKDIR` | `$TMPDIR/oci-unpacker` | 请求临时目录与样例镜像存放位置 |

## Docker

```bash
docker compose up --build      # 构建并启动，监听 8000
docker compose down
```

`Dockerfile` 与 `docker-compose.yml` 已随仓库提供；镜像内同样可用
`release=true` 做发版核对。
