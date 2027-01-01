import importlib.util
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('check_syntax', ROOT / 'scripts/ci/check-syntax.py')
SYNTAX = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SYNTAX)


class WorkflowSyntaxTests(unittest.TestCase):
    def test_extracts_shell_and_indentation(self):
        text = '''jobs:
  build:
    steps:
      - name: Bash
        run: |
          echo "${{ matrix.name }}"
          if true; then
            echo yes
          fi
      - name: PowerShell
        shell: pwsh
        run: |
          $value = '${{ github.ref }}'
          Write-Host $value
'''
        blocks = list(SYNTAX.workflow_blocks(text))
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0][1], 'bash')
        self.assertIn('  echo yes', blocks[0][2])
        self.assertNotIn('${{', blocks[0][2])
        self.assertEqual(blocks[1][1], 'pwsh')
        self.assertEqual(blocks[1][2].splitlines()[0], "$value = 'workflow_value'")

    def test_required_release_artifacts_are_preserved(self):
        text = (ROOT / '.github/workflows/build-ffmpeg.yml').read_text()
        artifacts = set(re.findall(r'^\s*(?:av2_)?artifact: (ffmpeg-\S+)$', text, re.M))
        expected = {
            'ffmpeg-linux-nvidia.tar.xz', 'ffmpeg-linux-intel-qsv.tar.xz', 'ffmpeg-linux-amd.tar.xz',
            'ffmpeg-linux-arm.tar.xz', 'ffmpeg-linux-arm-av2.tar.xz', 'ffmpeg-linux-arm-nvidia.tar.xz',
            'ffmpeg-linux-x86-all.tar.xz', 'ffmpeg-linux-x86-all-av2.tar.xz',
            'ffmpeg-windows-nvidia.zip', 'ffmpeg-windows-intel-qsv.zip', 'ffmpeg-windows-amd-amf.zip',
            'ffmpeg-windows-arm64.zip', 'ffmpeg-windows-arm64-av2.zip', 'ffmpeg-windows-arm64-nvidia.zip',
            'ffmpeg-windows-arm64-nvidia-av2.zip', 'ffmpeg-windows-x86-all.zip',
            'ffmpeg-windows-x86-all-av2.zip', 'ffmpeg-macos-arm.tar.xz', 'ffmpeg-macos-arm-av2.tar.xz',
        }
        self.assertEqual(artifacts, expected)
        self.assertEqual(len(expected), 19)
        self.assertRegex(text, r'(?m)^  release:\n    name: 创建 GitHub Release')
        self.assertIn('if len(assets) != 19:', text)
        self.assertIn('Expected all 19 release assets', text)
        self.assertNotIn('if: false', text)
        for platform in ('linux', 'windows', 'macos'):
            self.assertIn(f'collect-dependency-sources.py --platform {platform}', text)
        self.assertIn('policy-rc.d', text)
        self.assertIn('NEEDRESTART_MODE=l', text)
        self.assertRegex(text, r'apt-get .*upgrade -y -qq')
        self.assertLess(text.index('policy-rc.d'), text.index('upgrade -y -qq'))
        self.assertNotIn('- id: x86-all-av2', text)
        self.assertNotIn('- id: arm64-av2', text)
        for job, following in (('linux', 'windows'), ('windows', 'macos-arm'), ('macos-arm', 'release')):
            section = text.split(f'\n  {job}:\n', 1)[1].split(f'\n  {following}:\n', 1)[0]
            self.assertIn('--enable-nonfree', section)
        windows = text.split('  windows:', 1)[1].split('  macos-arm:', 1)[0]
        self.assertIn('--enable-libjxl', windows)
        self.assertIn('--enable-cuda-nvcc', windows)
        self.assertNotIn('--enable-cuda-llvm', windows)

    def test_ubuntu_mirror_is_azure_and_snap_packages_are_held(self):
        text = (ROOT / '.github/workflows/build-ffmpeg.yml').read_text()
        self.assertIn('切换 Ubuntu 软件源到 Azure 镜像', text)
        self.assertIn('http://azure.archive.ubuntu.com/ubuntu/', text)
        for mirror in ('http://archive.ubuntu.com', 'https://archive.ubuntu.com',
                       'http://security.ubuntu.com', 'https://security.ubuntu.com',
                       'http://ports.ubuntu.com', 'https://ports.ubuntu.com'):
            self.assertNotIn(mirror, text)
        # Snap transitional packages (firefox) run snap in their preinst and
        # fail the whole upgrade when the snap store is slow; hold them first.
        self.assertIn('apt-mark hold', text)
        self.assertIn("'firefox*'", text)
        self.assertLess(text.index('apt-mark hold'), text.index('upgrade -y -qq'))
        gcc_step = text.split('name: 使用 GCC 16.2', 1)[1].split('- name:', 1)[0]
        self.assertIn('MIRROR="http://azure.archive.ubuntu.com/ubuntu"', gcc_step)

    def test_avm_follows_the_branch_head(self):
        for name in ('build-avm.sh', 'build-avm-windows.ps1'):
            script = (ROOT / 'scripts/ci' / name).read_text()
            self.assertIn('--branch main', script)
            self.assertNotIn('--branch av2-enc', script)
            self.assertNotRegex(script, r'\b224c347d')
        self.assertFalse((ROOT / 'scripts/ci/avm-ref.txt').exists())

    def test_windows_cuda_uses_minimal_redistributables(self):
        # The 2.6 GB local installer could not fit the 14 GB runner and the
        # installer sporadically exits with 0xE0E00064. Both Windows x64 and
        # ARM64 assemble the needed compiler/runtime packages from NVIDIA's
        # redistributable zips instead of running the installer.
        text = (ROOT / '.github/workflows/build-ffmpeg.yml').read_text()
        windows = text.split('  windows:', 1)[1].split('  macos-arm:', 1)[0]
        self.assertNotIn('mjun0812/setup-cuda', windows)
        self.assertIn("$platform = if ('${{ matrix.cuda_native_arm }}' -eq 'true') { 'windows-arm64' } else { 'windows-x86_64' }", windows)
        self.assertIn('redistrib_${candidate}.0.json', windows)
        self.assertIn("$components = @('cuda_nvcc', 'cuda_crt', 'cuda_cudart', 'cccl', 'libnvvm', 'libnvptxcompiler')", windows)
        self.assertNotIn("'-s', 'cuda_nvcc'", windows)
        self.assertNotIn("@('-y', '-gm2', '-s', '-n')", windows)
        self.assertIn(r'"lib\$arch\cuda.lib"', windows)
        self.assertIn(r'"lib\$arch\cudart.lib"', windows)
        self.assertIn(r'"$root\bin\$arch" | Out-File $env:GITHUB_PATH', windows)
        self.assertIn('CUDA_LIB_DIR="${CUDA_HOME_MIXED}/lib/${ARCH}"', windows)
        self.assertIn('CL="${CUDA_HOME_MIXED}/lib/${VSCMD_ARG_TGT_ARCH:-x64}"', windows)
        self.assertNotIn(r"C:\hostedtoolcache\windows\Python", windows)

    def test_pwsh_blocks_avoid_readonly_variables(self):
        # $HOME/$Host/$Error etc. are read-only in PowerShell; assigning them
        # fails at runtime, which a syntax check cannot catch.
        text = (ROOT / '.github/workflows/build-ffmpeg.yml').read_text()
        reserved = ('home', 'host', 'error', 'input', 'args', 'this', 'true', 'false', 'null', 'pid')
        for line, shell, source in SYNTAX.workflow_blocks(text):
            if shell != 'pwsh':
                continue
            for match in re.finditer(r'(?m)^\s*\$(\w+)\s*=', source):
                self.assertNotIn(match.group(1).lower(), reserved,
                                 f'workflow:{line} assigns read-only ${match.group(1)}')

    def test_hardware_expectations_match_each_artifact(self):
        text = (ROOT / '.github/workflows/build-ffmpeg.yml').read_text()
        rows = dict(re.findall(r'(?m)^\s+- id: (\S+)\n(.*?)(?=^\s+- id: |^    steps:)', text, re.S))
        self.assertIn('--require-hwaccel cuda', rows['nvidia'])
        self.assertIn('--require-hwaccel vaapi', rows['arm'])
        self.assertIn('--require-hwaccel d3d11va', rows['arm64'])
        self.assertIn('--require-hwaccel videotoolbox', text)
        self.assertNotRegex(text, r"verify_args: ''")


if __name__ == '__main__':
    unittest.main()
