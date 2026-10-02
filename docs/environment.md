# 开发环境与锁文件

产品使用 Python，开发环境由 Conda 管理。目标平台为 Windows win-64，
包全部来自 conda-forge。P1 已建立本地服务基础，环境重建和安装形态有独立验证；
真实客户端接入仍未启用，锁定环境不等同于接入验收。

## 依赖从哪里维护

只在 `pyproject.toml` 编辑直接依赖和 Python 约束：

- `project.dependencies`：产品运行依赖。
- `project.optional-dependencies.dev`：测试与静态检查。
- `project.optional-dependencies.tooling`：依赖锁定、构建以及本项目包的安装工具。
  这些工具不属于产品运行依赖。这里的 pip 来自 conda-forge，仅用于安装本项目
  自己构建的本地 wheel，使用 `--no-deps --no-index`，不用于补装第三方依赖。
- `tool.conda-lock`：唯一渠道和目标平台；Python 精确版本在其 dependencies 表中。

`locks/conda-lock.yml` 是 conda-lock 生成的统一锁文件，包含精确版本、包 URL、
构建与校验值。`locks/conda-win-64.lock` 和 `environment.yml` 均由它派生，
包含 main、dev、tooling 三组。不要手工修改派生文件里的版本。

`.gitattributes` 对统一锁、explicit 锁及 environment.yml 设置 `-text`，
保留它们的字节，避免不同平台的 Git 换行转换使来源 SHA-256 对不上。
若统一锁发生任何字节变化，应从同一份锁重新生成派生清单，不手改哈希注释。

产品不能因为工程工具间接安装了 requests 等包，就直接依赖它们。
新增直接导入时须同步修改依赖声明，再审查锁文件差异。

## 重新解析

以下命令只求解候选，不安装环境。先指定实际存在、已批准的解释器和 Conda
可执行文件绝对路径；不要依赖全局 `python`，也不要自动下载另一套求解器。
使用版本或渠道发生变化时，先审查差异。当前工具基线为 conda-lock 4.0.2。

```powershell
& $ProjectPython -X utf8 -m conda_lock lock `
  --conda $CondaExe --no-mamba --no-micromamba `
  --platform win-64 --channel conda-forge `
  --file pyproject.toml --lockfile locks/conda-lock.yml `
  --extras tooling --without-cuda
```

求解时临时目录及日志应放在项目外。首次换渠道时比较版本、构建、来源及传递依赖；
求解失败要保留错误，不自行更换版本、混回其他渠道或使用 pip 绕过。

包缓存与证据分开，使用较短的固定目录，例如用户数据目录下的 `cache/conda`。
安装进程的 `CONDA_PKGS_DIRS` 只指定这个目录，不把深层证据目录拼入回退列表。
缓存路径还会拼接包名及包内相对路径，必须为完整解包路径留出余量；不能只看
缓存目录本身的长度。工具不要求用户修改 Windows 系统长路径设置。

解析成功并审查后，用一个全新的项目外目录派生文件：

```powershell
& $ProjectPython -X utf8 scripts/render_environment.py --work-dir $ExternalNewDirectory
```

脚本调用 conda-lock 的 render 接口，不重新求解、不安装包；确认输出来源为
conda-forge 后，在可读清单加入 `nodefaults`，避免继承用户默认渠道。
它记录统一锁文件的 SHA-256，不改动依赖版本。

## 创建候选环境：由环境负责人执行

先确认新环境名未被占用，保留原环境，再按已审查的锁文件创建。
这里的 `$NewEnvironmentName` 由环境负责人确定，不能填入需要保留的旧环境名。

```powershell
& $ProjectPython -X utf8 -m conda_lock install `
  --conda $CondaExe --no-mamba --no-micromamba `
  --name $NewEnvironmentName --dev --extras tooling locks/conda-lock.yml
```

创建后核对实际解释器、各包版本及来源，再进行导入和产品检查。
维护者可运行保存在本地的完整测试；公开仓库不含该套件，静态检查命令见 README。
包 URL 与校验值来自锁文件，不能以“安装退出码为 0”替代这些核对。
统一锁文件包含各包的 SHA-256；当前 conda-lock 4.0.2 向 Conda 提交的安装清单
使用 `URL#md5`。锁文件自身的 SHA-256、包的 SHA-256 元数据和安装时的包校验
必须分别记录，不能仅凭锁中存在 SHA-256 宣称安装已按它逐包校验。
不要在锁定环境中随意运行未指定渠道的安装命令；后续变更应从声明与锁文件开始，
必要的环境级渠道配置由环境负责人设置。无需为了运行本项目改变全局渠道。

安装环境、切换 VS Code 解释器、更新客户端 hook 配置是不同操作，需要分别处理。
普通用户的 Windows EXE 分发属于后续发布阶段，不要求最终用户安装开发用工具。

## 构建和安装本项目

产品包建立后，在已批准并核对的候选解释器中执行；本节不是自动安装入口。
构建依赖已经来自 Conda 锁文件，必须关闭构建隔离，避免另建环境从 PyPI 补依赖。
本机与后续构建自动化均使用同样的约束：

```powershell
& $ProjectPython -X utf8 -m build --no-isolation --wheel --outdir $ExternalWheelDirectory
& $ProjectPython -X utf8 -m pip install --no-deps --no-index $LocalWheelPath
```

开发时如需直接安装源码目录，使用：

```powershell
& $ProjectPython -X utf8 -m pip install --no-deps --no-index --no-build-isolation .
```

缺少构建依赖时停止，由环境负责人处理，不去掉上述参数绕过。
产物和安装记录保存在项目外；执行前仍须满足对应的环境修改授权。

## 当前渠道的包粒度

当前锁定的 conda-forge `fastapi` 元包还依赖 fastapi-core、fastapi-cli、
uvicorn-standard 等，比 PyPI 的同名核心安装包含更多组件。不能因此在产品里
隐式依赖这些附加组件。服务实现时应明确 Uvicorn 的 HTTP／WebSocket 后端，
避免由环境里恰好装了哪些模块决定行为；是否精简为 fastapi-core 在服务实现时
决定，改变后重新锁定并审查。本轮候选保持原依赖选择。

参考：[conda-lock 的 pyproject 支持](https://conda.github.io/conda-lock/src_pyproject/)、
[Conda 渠道管理](https://docs.conda.io/projects/conda/en/stable/user-guide/tasks/manage-channels.html)。
