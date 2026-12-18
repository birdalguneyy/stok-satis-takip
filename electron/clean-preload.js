const {contextBridge,ipcRenderer}=require('electron');
contextBridge.exposeInMainWorld('clean',(op,data)=>ipcRenderer.invoke('gallus-clean',op,data));
