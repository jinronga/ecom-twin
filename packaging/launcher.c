// 电商分身.app 的入口。直接加载包里自带的 Python，不另起进程：
// 这样麦克风、通知这些授权认的是「电商分身」，不是某个 python。
#include <dlfcn.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int main(void) {
  char exe[PATH_MAX], real[PATH_MAX], python[PATH_MAX], library[PATH_MAX], resources[PATH_MAX];
  uint32_t size = sizeof exe;
  if (_NSGetExecutablePath(exe, &size) != 0 || !realpath(exe, real)) return 1;
  for (int i = 0; i < 2; i++) *strrchr(real, '/') = 0;  // …/Contents/MacOS/x → …/Contents
  snprintf(python, sizeof python, "%s/Resources/python/bin/python3", real);
  snprintf(library, sizeof library, "%s/Resources/python/lib/lib" PYLIB ".dylib", real);
  snprintf(resources, sizeof resources, "%s/Resources/app", real);
  setenv("ECOM_TWIN_RESOURCES", resources, 1);
  setenv("PYTHONDONTWRITEBYTECODE", "1", 1);  // 往包里写缓存会弄坏签名
  void *lib = dlopen(library, RTLD_NOW | RTLD_GLOBAL);
  int (*run)(int, char **) = lib ? (int (*)(int, char **))dlsym(lib, "Py_BytesMain") : NULL;
  if (!run) { fprintf(stderr, "%s\n", dlerror()); return 1; }
  char *argv[] = {python, "-m", "ecom_twin.cli", "app", NULL};
  return run(4, argv);
}
