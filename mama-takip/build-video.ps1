$ErrorActionPreference='Stop'
Push-Location (Split-Path $PSScriptRoot -Parent)
try {
 $ff=python -c "import imageio_ffmpeg;print(imageio_ffmpeg.get_ffmpeg_exe())"
 if($LASTEXITCODE){throw 'FFmpeg bulunamadı'}
 python -m PyInstaller --noconfirm --onefile --console --name GallusVideo --exclude-module imageio_ffmpeg --collect-all av --add-binary "$ff;." --distpath build --workpath build/video-work --specpath build mama-takip/MamaTakip.py
 if($LASTEXITCODE){throw 'Derleme başarısız'}
} finally {Pop-Location}
