load("@rules_android//rules:rules.bzl", "android_library")
load("@rules_flutter_android//flutter:composition.bzl", "android_native_files")
load("@rules_flutter_android//flutter:defs.bzl", "flutter_native_contribution")
load("@rules_foreign_cc//foreign_cc:defs.bzl", "cmake")
load("@rules_kotlin//kotlin:android.bzl", "kt_android_library")

_NDK = Label("@androidndk_cmake//:ndk_source_properties")
_COROUTINES_CORE = Label("@flutter_maven//:org_jetbrains_kotlinx_kotlinx_coroutines_core_jvm")

def jni_recipe(name, info):
    android_library(
        name = name,
        srcs = info.android_srcs + native.glob(["java/src/main/java/**/*.java"]),
        manifest = info.android_manifest,
        custom_package = info.namespace,
        exports_manifest = True,
        proguard_specs = ["android/consumer-rules.pro"],
        deps = [info.embedding, _COROUTINES_CORE] + info.plugin_deps + info.coordinates,
    )
    native.filegroup(name = "c_sources", srcs = native.glob(["src/**"]) + ["pubspec.yaml"])
    libraries = {}
    for abi in info.abis:
        compiled = name + "_cmake_" + abi
        staged = name + "_native_" + abi
        cmake(
            name = compiled,
            lib_source = ":c_sources",
            build_data = [_NDK],
            working_directory = "src",
            cache_entries = {
                "ANDROID_ABI": abi,
                "ANDROID_PLATFORM": "android-{}".format(info.api_level),
                "CMAKE_TOOLCHAIN_FILE": "$$(dirname $$(realpath $$EXT_BUILD_ROOT$$/$(execpath {})))/build/cmake/android.toolchain.cmake".format(_NDK),
                "CMAKE_SHARED_LINKER_FLAGS": "-Wl,-z,max-page-size=16384 -Wl,--strip-all",
            },
            generate_args = ["-GNinja"],
            install = False,
            out_shared_libs = ["libdartjni.so"],
            postfix_script = "mkdir -p $$INSTALLDIR/lib && cp libdartjni.so $$INSTALLDIR/lib/",
        )
        android_native_files(name = staged, src = [":" + compiled], abi = abi)
        libraries[abi] = ":" + staged
    flutter_native_contribution(name = name + "_flutter_native", libraries = libraries)

def cronet_http_recipe(name, info):
    kt_android_library(
        name = name,
        srcs = info.android_srcs,
        manifest = info.android_manifest,
        custom_package = info.namespace,
        exports_manifest = 1,
        resource_files = info.resource_files,
        deps = [info.embedding] + info.plugin_deps + [
            dep
            for dep in info.coordinates
            if not dep.endswith(":org_chromium_net_cronet_embedded")
        ],
    )
    flutter_native_contribution(name = name + "_flutter_native", empty = True)
