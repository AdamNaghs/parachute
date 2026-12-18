// Build check only (scripts/build_app.sh compiles it into build/; never in the app, never signed or shipped):
// import modules with Parachute.app's OWN Python (its libpython, stdlib, lib-dynload and app_packages), so files
// cleanup_paths removed are really tested. Configured like Briefcase's launcher (briefcase-macOS-Xcode-template
// v0.4.8 main.m: isolated, no bytecode, home and search paths set, app_packages added with site.addsitedir), minus
// its env lookups: no PYTHON* variable or BRIEFCASE_MAIN_MODULE reaches it.
//   smoke_runner /absolute/path/Parachute.app module...
// Exit 0 if every module imports, 1 if any fails (each named on stdout), 2 if Python can't start.
#include <Python.h>
#include <dlfcn.h>
#include <limits.h>
#include <stdio.h>
#include <string.h>

static const char CHECK[] =
    "import importlib, site, sys\n"
    "app, packages, names = sys.argv[1], sys.argv[2], sys.argv[3:]\n"
    "site.addsitedir(packages)\n"  // as the launcher: app_packages, running its .pth files
    "outside = [p for p in sys.path if not p.startswith(app)]\n"
    "if outside:\n"
    "    print(f'smoke: FAILED: sys.path outside the app: {outside}', flush=True)\n"
    "    sys.exit(1)\n"
    "failed = []\n"
    "for name in names:\n"
    "    try:\n"
    "        importlib.import_module(name)\n"
    "    except BaseException as e:\n"
    "        failed.append(name)\n"
    "        print(f'smoke: FAILED: import {name}: {type(e).__name__}: {e}', flush=True)\n"
    "print(f'smoke: {len(names) - len(failed)}/{len(names)} imports ok with the app\\'s own Python', flush=True)\n"
    "sys.exit(1 if failed else 0)\n";

static int failed(const char *what, PyStatus status) {
    fprintf(stderr, "smoke: FAILED: %s: %s\n", what, status.err_msg ? status.err_msg : "?");
    return 2;
}

int main(int argc, char **argv) {
    if (argc < 3 || argv[1][0] != '/') {
        fprintf(stderr, "usage: %s /absolute/path/App.app module...\n", argv[0]);
        return 2;
    }
    const char *app = argv[1];
    char home[PATH_MAX], path[PATH_MAX], packages[PATH_MAX];
    snprintf(home, sizeof home, "%s/Contents/Frameworks/Python.framework/Versions/%d.%d", app, PY_MAJOR_VERSION,
             PY_MINOR_VERSION);
    snprintf(packages, sizeof packages, "%s/Contents/Resources/app_packages", app);

    PyPreConfig preconfig;
    PyPreConfig_InitIsolatedConfig(&preconfig);
    preconfig.utf8_mode = 1;
    preconfig.configure_locale = 1;
    PyStatus status = Py_PreInitialize(&preconfig);
    if (PyStatus_Exception(status)) return failed("pre-initialize", status);

    PyConfig config;
    PyConfig_InitIsolatedConfig(&config);
    config.isolated = 1;  // as InitIsolatedConfig already sets them, spelled out: what the check relies on
    config.use_environment = 0;
    config.user_site_directory = 0;
    config.write_bytecode = 0;  // never a .pyc in the bundle
    config.buffered_stdio = 0;
    config.module_search_paths_set = 1;
    status = PyConfig_SetBytesString(&config, &config.home, home);
    const char *dirs[] = {"%s/lib/python%d.%d", "%s/lib/python%d.%d/lib-dynload"};
    for (int i = 0; i < 2 && !PyStatus_Exception(status); i++) {
        snprintf(path, sizeof path, dirs[i], home, PY_MAJOR_VERSION, PY_MINOR_VERSION);
        wchar_t *w = Py_DecodeLocale(path, NULL);
        status = PyWideStringList_Append(&config.module_search_paths, w);
        PyMem_RawFree(w);
    }
    snprintf(path, sizeof path, "%s/Contents/Resources/app", app);
    wchar_t *w = Py_DecodeLocale(path, NULL);
    if (!PyStatus_Exception(status)) status = PyWideStringList_Append(&config.module_search_paths, w);
    PyMem_RawFree(w);
    // sys.argv = [smoke_runner, app, app_packages, modules...]: parse_argv is off in an isolated config
    char *args[argc + 1];
    args[0] = argv[0], args[1] = (char *)app, args[2] = packages;
    for (int i = 2; i < argc; i++) args[i + 1] = argv[i];
    if (!PyStatus_Exception(status)) status = PyConfig_SetBytesArgv(&config, argc + 1, args);
    if (!PyStatus_Exception(status)) status = Py_InitializeFromConfig(&config);
    PyConfig_Clear(&config);
    if (PyStatus_Exception(status)) return failed("initialize", status);

    Dl_info info;  // the libpython dyld loaded must be the app's (rpath), not some other Python
    if (!dladdr((void *)Py_InitializeFromConfig, &info) || strncmp(info.dli_fname, app, strlen(app)) != 0) {
        fprintf(stderr, "smoke: FAILED: libpython is %s, not the app's\n", info.dli_fname ? info.dli_fname : "?");
        return 2;
    }
    return PyRun_SimpleString(CHECK) == 0 ? 0 : 2;  // sys.exit() in CHECK exits with its own code
}
