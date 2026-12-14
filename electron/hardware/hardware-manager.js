'use strict';

const { PrinterAdapter } = require('./printer-adapter');
const { BarcodeAdapter } = require('./barcode-adapter');
const { ScaleAdapter } = require('./scale-adapter');
const { CashDrawerAdapter } = require('./cash-drawer-adapter');
const { CameraAdapter } = require('./camera-adapter');
const { AiVisionBridge } = require('./ai-vision-bridge');

class HardwareManager {
  constructor(options = {}) {
    this.printer = new PrinterAdapter(options);
    this.barcode = new BarcodeAdapter(options);
    this.scale = new ScaleAdapter(options);
    this.cashDrawer = new CashDrawerAdapter(options);
    this.camera = new CameraAdapter(options);
    this.aiVision = new AiVisionBridge(options);
  }

  async getAllStatuses() {
    const printerStatus = await this.printer.getStatus();
    return {
      printer: printerStatus,
      barcode: this.barcode.getStatus(),
      scale: this.scale.getStatus(),
      cashDrawer: this.cashDrawer.getStatus(),
      camera: this.camera.getStatus(),
      aiVision: this.aiVision.getStatus()
    };
  }

  getCompactSummary() {
    return {
      barcode_mode: this.barcode.mode,
      scale_status: this.scale.getStatus().status,
      drawer_status: this.cashDrawer.getStatus().status,
      camera_status: this.camera.getStatus().status,
      ai_vision_status: this.aiVision.getStatus().status
    };
  }
}

module.exports = { HardwareManager };
