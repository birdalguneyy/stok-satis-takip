const {contextBridge,ipcRenderer}=require('electron');
contextBridge.exposeInMainWorld('video',(op,data)=>ipcRenderer.invoke('gallus-video',op,data));
