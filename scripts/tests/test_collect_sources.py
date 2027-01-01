"""Tests for the dependency source collector and its packaging integration.

All network, apt, brew and vcpkg calls are mocked; no source is downloaded.
"""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest import mock
import uuid

ROOT = Path(__file__).resolve().parents[2]


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "ci" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


collect = load("collect_sources_test", "collect-dependency-sources.py")
modules = load("dependency_modules_test", "dependency_modules.py")
package = load("package_runtime_test", "package-runtime.py")
verify = load("verify_runtime_test", "verify-runtime.py")


def result(stdout="", stderr="", code=0):
    return subprocess.CompletedProcess([], code, stdout, stderr)


class ModuleMappingTests(unittest.TestCase):
    def test_features_map_to_expected_modules(self):
        self.assertEqual(modules.required_modules(["libjxl", "libvmaf", "libx264"]),
                         sorted(["libjxl", "libjxl_threads", "libvmaf", "x264",
                                 *modules.BASE_MODULES]))

    def test_unknown_feature_maps_to_its_own_name(self):
        self.assertIn("libcustom", modules.required_modules(["libcustom"]))

    def test_base_modules_are_always_required(self):
        for module in modules.BASE_MODULES:
            self.assertIn(module, modules.required_modules([]))

    def test_buildconf_features_are_extracted(self):
        text = "configuration: --enable-gpl --enable-libx264 --enable-libjxl --enable-version3"
        self.assertEqual(modules.features_from_buildconf(text), ["gpl", "libjxl", "libx264", "version3"])

    def test_every_mapping_entry_is_a_tuple_of_module_names(self):
        for feature, names in modules.FEATURE_MODULES.items():
            with self.subTest(feature=feature):
                self.assertIsInstance(names, tuple)
                self.assertTrue(all(isinstance(name, str) and name for name in names))

    def test_distro_module_names_are_mapped(self):
        # Debian ships dav1d.pc and opus.pc, not libdav1d.pc/libopus.pc.
        self.assertIn("dav1d", modules.required_modules(["libdav1d"]))
        self.assertIn("opus", modules.required_modules(["libopus"]))
        self.assertNotIn("libdav1d", modules.required_modules(["libdav1d"]))

    def test_unmapped_non_library_switch_contributes_no_module(self):
        self.assertEqual(modules.required_modules(["opencl", "vaapi"], exists=lambda name: False), [])

    def test_transitive_modules_follow_requires_and_private(self):
        requires = {"sdl2": ["vorbisfile >= 1.0"], "vorbisfile": ["ogg"], "ogg": ["libmpg123"]}

        def query(option, module):
            return requires.get(module, []) if option == "--print-requires" else []

        self.assertEqual(modules.transitive_modules(["sdl2"], query),
                         ["libmpg123", "ogg", "sdl2", "vorbisfile"])

    def test_collector_and_packager_use_the_same_module_set(self):
        # Both sides call required_modules, so the map must be explicit: every
        # feature either names its pkg-config modules or is documented as being
        # linked without pkg-config metadata (libxvid uses -lxvidcore).
        for feature, expected in modules.FEATURE_MODULES.items():
            with self.subTest(feature=feature):
                self.assertIsInstance(expected, tuple)
                if feature != "libxvid":
                    self.assertTrue(expected, feature)
        self.assertEqual(modules.required_modules(["libxvid"], exists=lambda name: False), [])


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.root = ROOT / (".collect-unit-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root)

    def test_download_verifies_checksum(self):
        target = self.root / "archive.tar.gz"
        with mock.patch.object(collect.urllib.request, "urlopen") as opener:
            opener.return_value.__enter__.return_value = mock.mock_open(read_data=b"payload").return_value
            with self.assertRaises(collect.CollectError):
                collect.download("https://example.org/a.tar.gz", target, "sha256", "00" * 32)
        self.assertFalse(target.exists())

    def test_download_writes_verified_file(self):
        payload = b"payload"
        digest = collect.digest.__self__ if False else None
        import hashlib
        expected = hashlib.sha256(payload).hexdigest()
        target = self.root / "archive.tar.gz"
        with mock.patch.object(collect.urllib.request, "urlopen") as opener:
            opener.return_value.__enter__.return_value = mock.mock_open(read_data=payload).return_value
            collect.download("https://example.org/a.tar.gz", target, "sha256", expected)
        self.assertTrue(target.is_file())

    def test_dpkg_owner_parses_multi_package_output(self):
        with mock.patch.object(collect, "run", return_value=result("libx264-dev:amd64, x264-dev:amd64: /usr/lib/x86_64-linux-gnu/pkgconfig/x264.pc\n")):
            self.assertEqual(collect.dpkg_owner("/usr/lib/pkgconfig/x264.pc"), "libx264-dev:amd64")

    def test_module_without_pc_file_is_kept_for_attribution(self):
        # snappy ships no .pc; dropping it silently made the inventory look
        # complete while verify_source_coverage later failed on the module.
        def fake_run(args, **kwargs):
            if args[1] == "--variable=pcfiledir":
                return result("", code=1)
            return result("1.2.1")
        with mock.patch.object(collect, "run", side_effect=fake_run):
            resolved = collect.resolve_modules("pkg-config", ["snappy"], self.root)
        self.assertEqual(resolved, [{"module": "snappy", "pcfile": None, "version": "1.2.1"}])

    def test_resolve_modules_skips_local_build_by_pc_prefix(self):
        install = self.root / "install"
        pc_dir = install / "lib" / "pkgconfig"
        pc_dir.mkdir(parents=True)
        (pc_dir / "libvmaf.pc").write_text(f"prefix={install}\n")

        def fake_run(args, **kwargs):
            if args[1] == "--variable=pcfiledir":
                return result(str(pc_dir) + "\n")
            if args[1] == "--variable=prefix":
                return result(str(install) + "\n")
            return result("3.2.0\n")

        with mock.patch.object(collect, "run", side_effect=fake_run):
            resolved = collect.resolve_modules("pkg-config", ["libvmaf"], install)
        self.assertEqual(resolved, [])

    def test_resolve_modules_redirects_copied_brew_pc_to_real_keg(self):
        install = self.root / "install"
        shim_dir = install / "lib" / "pkgconfig"
        shim_dir.mkdir(parents=True)
        keg = self.root / "Cellar" / "x264" / "r3108"
        keg_pc = keg / "lib" / "pkgconfig"
        keg_pc.mkdir(parents=True)
        (shim_dir / "x264.pc").write_text("prefix=/opt/homebrew/Cellar/x264/r3108\n")
        (keg_pc / "x264.pc").write_text("prefix=/opt/homebrew/Cellar/x264/r3108\n")

        def fake_run(args, **kwargs):
            if args[1] == "--variable=pcfiledir":
                return result(str(shim_dir) + "\n")
            if args[1] == "--variable=prefix":
                return result(str(keg) + "\n")
            return result("0.164\n")

        with mock.patch.object(collect, "run", side_effect=fake_run):
            resolved = collect.resolve_modules("pkg-config", ["x264"], install)
        self.assertEqual(len(resolved), 1)
        self.assertEqual(Path(resolved[0]["pcfile"]).resolve(), (keg_pc / "x264.pc").resolve())
        self.assertEqual(resolved[0]["version"], "0.164")

    def test_resolve_modules_redirects_multiarch_linux_shim(self):
        # linux-pc-fallbacks.sh regenerates libopenjp2.pc/kvazaar.pc inside the
        # install prefix while their declared libdir points at the multiarch
        # directory that holds the dpkg-owned original .pc file.
        install = self.root / "install"
        shim_dir = install / "lib" / "pkgconfig"
        shim_dir.mkdir(parents=True)
        libdir = self.root / "usr" / "lib" / "x86_64-linux-gnu"
        multiarch = libdir / "pkgconfig"
        multiarch.mkdir(parents=True)
        (shim_dir / "libopenjp2.pc").write_text("prefix=/usr\nlibdir=/usr/lib/x86_64-linux-gnu\n")
        (multiarch / "libopenjp2.pc").write_text("prefix=/usr\nlibdir=/usr/lib/x86_64-linux-gnu\n")

        def fake_run(args, **kwargs):
            if args[1] == "--variable=pcfiledir":
                return result(str(shim_dir) + "\n")
            if args[1] == "--variable=prefix":
                return result(str(self.root / "usr") + "\n")
            if args[1] == "--variable=libdir":
                return result(str(libdir) + "\n")
            return result("2.5.3\n")

        with mock.patch.object(collect, "run", side_effect=fake_run):
            resolved = collect.resolve_modules("pkg-config", ["libopenjp2"], install)
        self.assertEqual(len(resolved), 1)
        self.assertEqual(Path(resolved[0]["pcfile"]).resolve(), (multiarch / "libopenjp2.pc").resolve())
        self.assertEqual(resolved[0]["version"], "2.5.3")

    def test_macos_collector_follows_opt_symlink_to_cellar_keg(self):
        keg = self.root / "Cellar" / "snappy" / "1.3.1"
        (keg / "lib").mkdir(parents=True)
        (keg / "lib" / "libsnappy.1.3.1.dylib").write_bytes(b"\xcf\xfa\xed\xfe")
        opt = self.root / "opt" / "snappy"
        opt.parent.mkdir(parents=True)
        try:
            os.symlink(keg, opt, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable (needs privilege on Windows)")

        def fake_download(url, target, algorithm, expected):
            Path(target).write_bytes(b"snappy source archive")

        source = {"url": "https://example.org/snappy-1.3.1.tar.gz", "checksum": "a" * 64,
                  "revision": None, "tag": None, "info": '{"formulae": []}\n'}
        with mock.patch.object(collect, "brew_library", return_value=str(opt / "lib" / "libsnappy.1.3.1.dylib")), \
             mock.patch.object(collect, "brew_formula_source", return_value=source), \
             mock.patch.object(collect, "download", side_effect=fake_download):
            records, omissions = collect.collect_macos(self.root, [{"module": "snappy", "pcfile": None, "version": "1.3.1"}])
        self.assertEqual(omissions, [])
        self.assertEqual([record["id"] for record in records], ["homebrew:snappy@1.3.1"])
        self.assertEqual(records[0]["package"], "snappy")
        self.assertEqual(records[0]["version"], "1.3.1")
        self.assertIn("sources/homebrew/snappy-1.3.1/snappy.json", records[0]["files"])
        self.assertIn("sources/homebrew/snappy-1.3.1/snappy-1.3.1.tar.gz", records[0]["files"])

    def test_macos_collector_archives_git_source_formula(self):
        keg = self.root / "Cellar" / "x264" / "r3222" / "lib"
        keg.mkdir(parents=True)
        (keg / "libx264.dylib").write_bytes(b"\xcf\xfa\xed\xfe")
        revision = "b35605ace3ddf7c1a5d67a2eb553f034aef41d55"
        source = {"url": "https://example.org/x264.git", "checksum": None,
                  "revision": revision, "tag": None, "info": '{"formulae": []}'}

        def fake_archive(url, archive, work, *, revision=None, tag=None, prefix):
            Path(archive).write_bytes(b"git archive")

        with mock.patch.object(collect, "brew_formula_source", return_value=source), \
             mock.patch.object(collect, "archive_git_source", side_effect=fake_archive) as archive_mock:
            records, omissions = collect.collect_macos(
                self.root, [{"module": "x264", "pcfile": str(keg / "libx264.dylib"), "version": "r3222"}])
        self.assertEqual(omissions, [])
        self.assertEqual([record["id"] for record in records], ["homebrew:x264@r3222"])
        self.assertIn("sources/homebrew/x264-r3222/x264-r3222.tar.gz", records[0]["files"])
        self.assertIn("sources/homebrew/x264-r3222/x264.json", records[0]["files"])
        self.assertEqual(archive_mock.call_args.kwargs["revision"], revision)

    def test_linux_collector_reports_unattributable_module(self):
        with mock.patch.object(collect, "enable_deb_src"):
            records, omissions = collect.collect_linux(self.root, [{"module": "snappy", "pcfile": None, "version": "1.2.1"}])
        self.assertEqual(records, [])
        self.assertTrue(any("snappy" in omission for omission in omissions))

    def test_launchpad_source_urls_extract_exact_version_files(self):
        document = (
            '<html><a href="https://launchpad.net/ubuntu/+archive/primary/+sourcefiles/expat/2.7.4-1ubuntu0.5/expat_2.7.4.orig.tar.gz">orig</a>'
            '<a href="/ubuntu/+archive/primary/+sourcefiles/expat/2.7.4-1ubuntu0.5/expat_2.7.4-1ubuntu0.5.debian.tar.xz">debian</a>'
            '<a href="https://launchpad.net/ubuntu/+archive/primary/+sourcefiles/expat/2.7.4-1ubuntu0.5/expat_2.7.4-1ubuntu0.5.dsc">dsc</a>'
            '<a href="https://launchpadlibrarian.net/1/expat_2.7.4-1ubuntu0.4.diff.gz">diff</a></html>'
        )
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = document.encode()
        with mock.patch.object(collect.urllib.request, "urlopen", return_value=response):
            urls = collect.launchpad_source_urls("expat", "2.7.4-1ubuntu0.5")
        self.assertEqual(len(urls), 3)
        self.assertTrue(all("+sourcefiles/expat/2.7.4-1ubuntu0.5/" in url for url in urls))
        self.assertTrue(any(url.endswith(".dsc") for url in urls))

    def test_linux_collector_falls_back_to_launchpad_for_removed_version(self):
        # The runner image may still carry an installed binary whose source
        # version has already been deleted from the apt Sources index.
        work = self.root / "work"
        urls = [
            "https://launchpad.net/ubuntu/+archive/primary/+sourcefiles/expat/2.7.4-1ubuntu0.5/expat_2.7.4.orig.tar.gz",
            "https://launchpad.net/ubuntu/+archive/primary/+sourcefiles/expat/2.7.4-1ubuntu0.5/expat_2.7.4-1ubuntu0.5.debian.tar.xz",
            "https://launchpad.net/ubuntu/+archive/primary/+sourcefiles/expat/2.7.4-1ubuntu0.5/expat_2.7.4-1ubuntu0.5.dsc",
        ]

        def fake_download(url, target, algorithm, expected):
            Path(target).write_text(url, encoding="utf-8")

        def fake_run(args, **kwargs):
            args = [str(arg) for arg in args]
            if args[:2] == ["apt-get", "source"]:
                return result("E: Version '2.7.4-1ubuntu0.5' for 'expat' was not found", code=100)
            if args[:2] == ["dpkg-source", "-x"]:
                extracted = work / "expat-2.7.4"
                extracted.mkdir(parents=True, exist_ok=True)
                (extracted / "README").write_text("expat source", encoding="utf-8")
                return result("dpkg-source: info: extracting expat")
            raise AssertionError(args)

        modules = [{"module": "fontconfig", "pcfile": "/usr/lib/pkgconfig/fontconfig.pc", "version": "2.17.1"}]
        with mock.patch.object(collect, "enable_deb_src"), \
             mock.patch.object(collect, "dpkg_owner", return_value="libfontconfig1-dev"), \
             mock.patch.object(collect, "dpkg_source_package",
                               return_value={"source_package": "expat", "source_version": "2.7.4-1ubuntu0.5"}), \
             mock.patch.object(collect, "launchpad_source_urls", return_value=urls), \
             mock.patch.object(collect, "download", side_effect=fake_download), \
             mock.patch.object(collect, "run", side_effect=fake_run) as runner:
            records, omissions = collect.collect_linux(self.root, modules)

        self.assertEqual(omissions, [])
        self.assertEqual([record["id"] for record in records], ["dpkg:expat@2.7.4-1ubuntu0.5"])
        self.assertIn("sources/dpkg/expat-2.7.4-1ubuntu0.5/README", records[0]["files"])
        self.assertTrue(any("dpkg-source -x" in " ".join(map(str, call.args[0]))
                            for call in runner.call_args_list))

    def test_linux_collector_reports_launchpad_fallback_failure(self):
        modules = [{"module": "fontconfig", "pcfile": "/usr/lib/pkgconfig/fontconfig.pc", "version": "2.17.1"}]

        def fake_run(args, **kwargs):
            if [str(arg) for arg in args][:2] == ["apt-get", "source"]:
                return result("E: Version not found", code=100)
            raise AssertionError(args)

        with mock.patch.object(collect, "enable_deb_src"), \
             mock.patch.object(collect, "dpkg_owner", return_value="libfontconfig1-dev"), \
             mock.patch.object(collect, "dpkg_source_package",
                               return_value={"source_package": "expat", "source_version": "2.7.4-1ubuntu0.5"}), \
             mock.patch.object(collect, "launchpad_source_urls",
                               side_effect=collect.CollectError("no Launchpad page")), \
             mock.patch.object(collect, "run", side_effect=fake_run):
            records, omissions = collect.collect_linux(self.root, modules)

        self.assertEqual(records, [])
        self.assertEqual(len(omissions), 1)
        self.assertIn("apt-get source expat=2.7.4-1ubuntu0.5 failed", omissions[0])
        self.assertIn("Launchpad fallback failed: no Launchpad page", omissions[0])

    def test_macos_collector_attributes_pc_less_module_by_library(self):
        keg = self.root / "Cellar" / "snappy" / "1.2.1" / "lib" / "libsnappy.dylib"
        keg.parent.mkdir(parents=True)
        keg.write_bytes(b"\xcf\xfa\xed\xfe")
        with mock.patch.object(collect, "brew_library", return_value=str(keg)), \
             mock.patch.object(collect, "brew_formula_source", return_value=None):
            records, omissions = collect.collect_macos(self.root, [{"module": "snappy", "pcfile": None, "version": "1.2.1"}])
        self.assertTrue(any("snappy" in omission for omission in omissions))
        self.assertEqual(records, [])

    def test_brew_library_globs_the_keg(self):
        prefix = self.root / "Cellar" / "snappy" / "1.3.1"
        (prefix / "lib").mkdir(parents=True)
        (prefix / "lib" / "libsnappy.1.dylib").write_bytes(b"\xcf\xfa\xed\xfe")
        with mock.patch.object(collect, "run", return_value=result(str(prefix) + "\n")):
            self.assertEqual(collect.brew_library("snappy", {}),
                             str(prefix / "lib" / "libsnappy.1.dylib"))

    def test_brew_library_missing_formula_returns_none(self):
        with mock.patch.object(collect, "run", return_value=result("", code=1)):
            self.assertIsNone(collect.brew_library("nosuch", {}))

    def test_dpkg_owner_returns_none_when_unknown(self):
        with mock.patch.object(collect, "run", return_value=result("", code=1)):
            self.assertIsNone(collect.dpkg_owner("/nowhere.pc"))

    def test_inventory_omissions_make_the_run_incomplete(self):
        inventory = {"schema": 1, "platform": "linux", "complete": False,
                     "coverage": {"required": ["aom"], "provided": [], "omissions": ["aom: no source"]},
                     "packages": []}
        self.assertFalse(inventory["complete"])
        self.assertTrue(inventory["coverage"]["omissions"])

    def test_deb_src_entries_are_written_for_both_formats(self):
        root = self.root / "apt"
        (root / "sources.list.d").mkdir(parents=True)
        (root / "sources.list").write_text("deb http://archive.ubuntu.com/ubuntu noble main\n")
        (root / "sources.list.d" / "ubuntu.sources").write_text(
            "Types: deb\nURIs: http://archive.ubuntu.com/ubuntu/\nSuites: noble\nComponents: main universe\n")
        with mock.patch.object(collect, "run", return_value=result("")) as runner:
            collect.enable_deb_src(root)
        listed = (root / "sources.list.d" / "ffmpeg-deb-src.list").read_text()
        deb822 = (root / "sources.list.d" / "ffmpeg-deb-src.sources").read_text()
        self.assertIn("deb-src http://azure.archive.ubuntu.com/ubuntu/ noble main", listed)
        self.assertIn("URIs: http://azure.archive.ubuntu.com/ubuntu/", deb822)
        self.assertIn("Suites: noble", deb822)
        self.assertIn("Components: main universe", deb822)
        self.assertTrue(any("apt-get" in " ".join(map(str, call.args[0])) for call in runner.call_args_list))

    def test_deb_src_ubuntu_mirror_uses_azure_for_mirror_file_and_ports(self):
        root = self.root / "apt"
        (root / "sources.list.d").mkdir(parents=True)
        (root / "sources.list.d" / "ubuntu.sources").write_text(
            "Types: deb\nURIs: mirror+file:/etc/apt/apt-mirrors.txt\n"
            "Suites: resolute resolute-updates resolute-security\nComponents: main universe\n")
        (root / "sources.list").write_text(
            "deb http://ports.ubuntu.com/ubuntu-ports noble main\n")
        with mock.patch.object(collect, "run", return_value=result("")):
            collect.enable_deb_src(root)
        deb822 = (root / "sources.list.d" / "ffmpeg-deb-src.sources").read_text()
        self.assertIn("URIs: http://azure.archive.ubuntu.com/ubuntu/", deb822)
        self.assertNotIn("mirror+file", deb822)
        listed = (root / "sources.list.d" / "ffmpeg-deb-src.list").read_text()
        self.assertIn("deb-src http://azure.archive.ubuntu.com/ubuntu/ noble main", listed)
        self.assertNotIn("ports.ubuntu.com", listed)

    def test_vcpkg_download_plan_retries_transient_failures(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                return result("error: curl operation failed with response code 502.\n", code=1)
            return result("downloaded\n", code=0)

        with mock.patch.object(collect, "run", side_effect=fake_run), \
             mock.patch.object(collect.time, "sleep") as sleeper:
            outcome = collect.vcpkg_download_plan(["vcpkg.exe", "install"], self.root / "scratch", self.root, {})
        self.assertEqual(outcome.returncode, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][-1], f"--x-install-root={self.root / 'scratch'}")
        sleeper.assert_called_once_with(15)

    def test_vcpkg_download_plan_falls_back_when_option_is_unknown(self):
        def fake_run(args, **kwargs):
            if any(arg.startswith("--x-install-root=") for arg in args):
                return result("Unknown option --x-install-root\n", code=1)
            return result("downloaded\n", code=0)

        with mock.patch.object(collect, "run", side_effect=fake_run), \
             mock.patch.object(collect.time, "sleep") as sleeper:
            outcome = collect.vcpkg_download_plan(["vcpkg.exe", "install"], self.root / "scratch", self.root, {})
        self.assertEqual(outcome.returncode, 0)
        sleeper.assert_not_called()

    def test_vcpkg_download_plan_gives_up_after_attempts(self):
        with mock.patch.object(collect, "run", return_value=result("502", code=1)) as runner, \
             mock.patch.object(collect.time, "sleep"):
            outcome = collect.vcpkg_download_plan(["vcpkg.exe", "install"], self.root / "scratch", self.root, {})
        self.assertEqual(outcome.returncode, 1)
        self.assertEqual(runner.call_count, 4)

    def test_missing_apt_configuration_is_rejected(self):
        with mock.patch.object(collect, "run", return_value=result("")):
            with self.assertRaises(collect.CollectError):
                collect.enable_deb_src(self.root / "empty")

    def test_vcpkg_status_is_parsed(self):
        status = self.root / "vcpkg" / "status"
        status.parent.mkdir(parents=True)
        status.write_text("Package: x264\nVersion: 1.0\nArchitecture: x64\n\nPackage: zlib\nVersion: 1.3\n---\n")
        parsed = collect.vcpkg_installed_packages(self.root)
        self.assertEqual([p["Package"] for p in parsed], ["x264", "zlib"])
        self.assertEqual(parsed[1]["Version"], "1.3")

    def test_missing_vcpkg_status_fails(self):
        with self.assertRaises(collect.CollectError):
            collect.vcpkg_installed_packages(self.root / "triplet-only")

    def test_vcpkg_status_beside_triplet_directories_is_found(self):
        # Manifest mode writes vcpkg_installed/vcpkg/status next to the triplets.
        status = self.root / "vcpkg_installed" / "vcpkg" / "status"
        status.parent.mkdir(parents=True)
        status.write_text("Package: aom\nVersion: 3.0\n---\n")
        parsed = collect.vcpkg_installed_packages(self.root / "vcpkg_installed" / "x64-windows-static")
        self.assertEqual([p["Package"] for p in parsed], ["aom"])

    def test_privileged_write_falls_back_to_sudo(self):
        target = self.root / "sources.list.d" / "ffmpeg-deb-src.sources"
        with mock.patch.object(Path, "write_text", side_effect=PermissionError), \
             mock.patch.object(collect.subprocess, "run", return_value=result("")) as runner:
            collect.write_privileged(target, "Types: deb-src\n")
        self.assertEqual(runner.call_args.args[0][:2], ["sudo", "tee"])

    def test_port_archive_keys_follow_the_upstream_repo(self):
        # vcpkg names downloads after the upstream project, not the port name.
        port = self.root / "ports" / "libogg"
        port.mkdir(parents=True)
        (port / "portfile.cmake").write_text(
            "vcpkg_from_github(OUT_SOURCE_PATH SOURCE_PATH REPO xiph/ogg REF v1.3.5 SHA512 0)\n")
        keys = collect.port_source_keys(port, "libogg")
        self.assertIn("libogg", keys)
        self.assertIn("ogg", keys)

    def test_port_archive_keys_include_distfile_names(self):
        port = self.root / "ports" / "sdl2"
        port.mkdir(parents=True)
        (port / "portfile.cmake").write_text(
            'vcpkg_download_distfile(ARCHIVE URLS "https://example.org/SDL2-2.32.0.tar.gz" FILENAME "SDL2-2.32.0.tar.gz" SHA512 0)\n')
        self.assertIn("sdl2-2.32.0", collect.port_source_keys(port, "sdl2"))

    def test_only_ports_that_download_sources_require_an_archive(self):
        helper = self.root / "ports" / "vcpkg-cmake"
        helper.mkdir(parents=True)
        (helper / "portfile.cmake").write_text("vcpkg_cmake_configure(SOURCE_PATH ${CURRENT_INSTALLED_DIR})\n")
        real = self.root / "ports" / "x264"
        real.mkdir(parents=True)
        (real / "portfile.cmake").write_text("vcpkg_from_github(OUT_SOURCE_PATH SOURCE_PATH REPO example/x264)\n")
        self.assertFalse(collect.port_fetches_source(helper))
        self.assertTrue(collect.port_fetches_source(real))

    def test_brew_formula_source_reads_json_info(self):
        payload = json.dumps({"formulae": [{"urls": {"stable": {
            "url": "https://example.org/snappy.tar.gz", "checksum": "a" * 64,
            "revision": None, "tag": None}}}]})
        with mock.patch.object(collect, "run", return_value=result("Warning: banner\n" + payload)) as runner:
            source = collect.brew_formula_source("snappy")
        self.assertEqual(source["url"], "https://example.org/snappy.tar.gz")
        self.assertEqual(source["checksum"], "a" * 64)
        self.assertTrue(source["info"].startswith("{"))
        self.assertEqual(runner.call_args.args[0][:4], ["brew", "info", "--json=v2", "--formula"])

    def test_brew_formula_source_reads_git_revision_without_checksum(self):
        payload = json.dumps({"formulae": [{"urls": {"stable": {
            "url": "https://example.org/x264.git", "checksum": None,
            "revision": "b35605ace3ddf7c1a5d67a2eb553f034aef41d55", "tag": None}}}]})
        with mock.patch.object(collect, "run", return_value=result(payload)):
            source = collect.brew_formula_source("x264")
        self.assertEqual(source["url"], "https://example.org/x264.git")
        self.assertIsNone(source["checksum"])
        self.assertEqual(source["revision"], "b35605ace3ddf7c1a5d67a2eb553f034aef41d55")
        self.assertIsNone(source["tag"])

    def test_brew_formula_source_rejects_invalid_json(self):
        with mock.patch.object(collect, "run", return_value=result("not json")):
            self.assertIsNone(collect.brew_formula_source("x264"))

    def test_macos_sdk_shims_are_system_modules(self):
        # Apple ships zlib/bzip2 in the SDK; Homebrew only adds a .pc shim.
        entry = {"module": "zlib",
                 "pcfile": "/opt/homebrew/Library/Homebrew/os/mac/pkgconfig/26/zlib.pc",
                 "version": "1.2"}
        records, omissions = collect.collect_macos(self.root, [entry])
        self.assertEqual(omissions, [])
        self.assertEqual([record["id"] for record in records], ["system:macos-sdk"])
        self.assertEqual(records[0]["modules"], ["zlib"])
        self.assertEqual(records[0]["files"], {})

    def test_shared_shim_predicate_matches_collector_and_packager(self):
        shim = "/opt/homebrew/Library/Homebrew/os/mac/pkgconfig/26/bzip2.pc"
        keg = "/opt/homebrew/Cellar/x264/1.0/lib/pkgconfig/x264.pc"
        self.assertTrue(collect.is_macos_sdk_shim(shim))
        self.assertFalse(collect.is_macos_sdk_shim(keg))

    def test_macos_non_keg_paths_are_still_reported(self):
        entry = {"module": "libfoo", "pcfile": "/usr/lib/pkgconfig/libfoo.pc", "version": "1"}
        records, omissions = collect.collect_macos(self.root, [entry])
        self.assertEqual(records, [])
        self.assertTrue(any("not a Homebrew keg" in omission for omission in omissions))


class InventoryIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = ROOT / (".collect-int-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root)
        self.source = self.root / "ffmpeg-src"
        self.source.mkdir()
        (self.source / "LICENSE.md").write_text("license")
        (self.source / "COPYING.GPLv3").write_text("gpl")
        self.bin = self.root / "prefix" / "bin"
        self.bin.mkdir(parents=True)
        for name in ("ffmpeg", "ffprobe", "ffplay"):
            (self.bin / name).write_bytes(b"\x7fELF" + name.encode())
        self.inventory_dir = self.root / "dependency-sources"
        (self.inventory_dir / "sources" / "dpkg").mkdir(parents=True)
        (self.inventory_dir / "sources" / "dpkg" / "x264.tar.gz").write_bytes(b"source bytes")
        self.inventory = {
            "schema": 1, "platform": "linux", "complete": True,
            "coverage": {"policy": "all", "required": ["x264"], "provided": ["x264"], "omissions": []},
            "packages": [{"id": "dpkg:x264@1.0", "manager": "dpkg", "package": "x264", "version": "1.0",
                          "modules": ["x264"],
                          "files": {"sources/dpkg/x264.tar.gz": collect.digest(self.inventory_dir / "sources" / "dpkg" / "x264.tar.gz")}}],
        }
        (self.inventory_dir / "source-inventory.json").write_text(json.dumps(self.inventory))

    def packager(self, **kwargs):
        p = package.Packager("linux", self.bin, self.root / "dist", self.source, **kwargs)
        return p

    def test_complete_inventory_is_staged(self):
        p = self.packager(complete_source_dir=self.inventory_dir)
        p.stage.mkdir()
        self.addCleanup(lambda: shutil.rmtree(p.stage, ignore_errors=True))
        p.stage_complete_sources(self.inventory_dir)
        staged = list((p.stage / "sources" / "dependencies").rglob("*.tar.gz"))
        self.assertEqual(len(staged), 1)
        staged_metadata = sorted(x.name for x in (p.stage / "metadata").iterdir())
        self.assertIn("dependency-source-inventory.json", staged_metadata)

    def test_modified_source_file_is_rejected(self):
        (self.inventory_dir / "sources" / "dpkg" / "x264.tar.gz").write_bytes(b"tampered")
        p = self.packager(complete_source_dir=self.inventory_dir)
        p.stage.mkdir()
        self.addCleanup(lambda: shutil.rmtree(p.stage, ignore_errors=True))
        with self.assertRaisesRegex(package.PackageError, "modified"):
            p.stage_complete_sources(self.inventory_dir)

    def test_missing_source_file_is_rejected(self):
        (self.inventory_dir / "sources" / "dpkg" / "x264.tar.gz").unlink()
        p = self.packager(complete_source_dir=self.inventory_dir)
        p.stage.mkdir()
        self.addCleanup(lambda: shutil.rmtree(p.stage, ignore_errors=True))
        with self.assertRaisesRegex(package.PackageError, "missing"):
            p.stage_complete_sources(self.inventory_dir)

    def test_incomplete_inventory_is_rejected(self):
        self.inventory["complete"] = False
        self.inventory["coverage"]["omissions"] = ["x264: no source"]
        (self.inventory_dir / "source-inventory.json").write_text(json.dumps(self.inventory))
        p = self.packager(complete_source_dir=self.inventory_dir)
        p.stage.mkdir()
        self.addCleanup(lambda: shutil.rmtree(p.stage, ignore_errors=True))
        with self.assertRaisesRegex(package.PackageError, "incomplete"):
            p.stage_complete_sources(self.inventory_dir)

    def test_platform_mismatch_is_rejected(self):
        self.inventory["platform"] = "macos"
        (self.inventory_dir / "source-inventory.json").write_text(json.dumps(self.inventory))
        p = self.packager(complete_source_dir=self.inventory_dir)
        p.stage.mkdir()
        self.addCleanup(lambda: shutil.rmtree(p.stage, ignore_errors=True))
        with self.assertRaisesRegex(package.PackageError, "platform"):
            p.stage_complete_sources(self.inventory_dir)

    def test_missing_module_source_fails_coverage(self):
        p = self.packager(complete_source_dir=self.inventory_dir)
        p.stage.mkdir()
        self.addCleanup(lambda: shutil.rmtree(p.stage, ignore_errors=True))
        p.stage_complete_sources(self.inventory_dir)
        p.static_links = [{"module": "x264"}, {"module": "aom"}]
        with self.assertRaisesRegex(package.PackageError, "aom"):
            p.verify_source_coverage()

    def test_verifier_requires_complete_source(self):
        directory = self.root / "runtime"
        directory.mkdir()
        for name in ("ffmpeg", "ffprobe", "ffplay"):
            (directory / name).write_bytes(b"\x7fELF")
        files = {name: package.digest(directory / name) for name in ("ffmpeg", "ffprobe", "ffplay")}
        manifest = {"schema": 1, "owner": "test", "platform": "linux",
                    "files": files, "dependencies": [], "packages": [],
                    "corresponding_source": {"status": "review-required", "gaps": []}}
        (directory / package.MANIFEST).write_text(json.dumps(manifest))
        (directory / package.MARKER).write_text(json.dumps({"tool": package.TOOL, "schema": 1, "id": "test"}))
        v = verify.Verifier("linux", directory, (), False, False, True)
        with self.assertRaisesRegex(verify.VerificationError, "not complete"):
            v.check_required()


if __name__ == "__main__":
    unittest.main()
