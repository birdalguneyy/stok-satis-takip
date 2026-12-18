# Kaynaktan derleme
Windows x64 ve PowerShell 7 kullanın. Proje kökünde npm ci çalıştırın. Python 3.14 ortamına numpy, opencv-python==4.12.0.88, av==19.1.0, imageio-ffmpeg, requests ve pyinstaller kurun. Ardından aşağıdaki komutlarla test edip paketleyin.

    python mama-takip/test_camera.py
    node mama-takip/test-bridge.js
    pwsh -File mama-takip/build-video.ps1
    npm run electron:build

GallusVideo.exe yalnız POS tarafından standart girdiyle çalıştırılır. Dağıtımda resources altına alınır. Kaynağa, Git'e veya çalıştırma bağımsız değişkenlerine kamera bilgisi koymayın. Yönetim ve kamera panelinin kaynakları electron/video* ve electron/clean* dosyalarındadır.
