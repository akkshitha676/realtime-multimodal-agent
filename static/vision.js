export class Vision {
  constructor(video, socket, update, canSend = () => true) {
    this.video = video;
    this.socket = socket;
    this.update = update;
    this.canSend = canSend;
    this.probe = document.createElement("canvas");
    this.probe.width = 48;
    this.probe.height = 27;
    this.probeContext = this.probe.getContext("2d", { willReadFrequently: true });
    this.canvas = document.createElement("canvas");
    this.context = this.canvas.getContext("2d");
    this.lastAccepted = -Infinity;
    this.lastEncoded = null;
    this.lastVideoTime = -1;
    this.noise = 1;
    this.stats = {
      captured: 0, accepted: 0, rejected: 0, jpegBytes: 0, wireBytes: 0,
      baselineRawBytes: 0, baselinePixels: 0, encodedPixels: 0, probePixels: 0,
    };
    this.timer = setInterval(() => this.sample(), 125);
  }

  sample() {
    const { video, stats } = this;
    if (video.readyState < 2 || this.lastVideoTime === video.currentTime) return;
    this.lastVideoTime = video.currentTime;
    const now = performance.now();
    const age = now - this.lastAccepted;
    stats.captured++;
    stats.baselinePixels += video.videoWidth * video.videoHeight;
    stats.baselineRawBytes = stats.baselinePixels * 3;
    const { width, height } = this.probe;
    this.probeContext.drawImage(video, 0, 0, width, height);
    const rgba = this.probeContext.getImageData(0, 0, width, height).data;
    const gray = new Uint8Array(width * height);
    stats.probePixels += gray.length;
    let difference = 0;
    for (let i = 0; i < gray.length; i++) {
      gray[i] = (77 * rgba[i * 4] + 150 * rgba[i * 4 + 1] + 29 * rgba[i * 4 + 2]) >> 8;
      if (this.lastEncoded) difference += Math.abs(gray[i] - this.lastEncoded[i]);
    }
    difference /= gray.length;
    const changed = difference > Math.max(7, this.noise * 3);
    if (!changed) this.noise = 0.95 * this.noise + 0.05 * difference;
    const interval = difference > 19 ? 250 : 600;
    if ((!this.lastEncoded || (changed && age >= interval) || age >= 2000) &&
        this.canSend() && this.socket.readyState === WebSocket.OPEN && this.socket.bufferedAmount < 4096) {
      const id = String(stats.captured);
      const slot = changed || !this.lastEncoded ? "scene" : "latest";
      let image = this.encode(slot === "scene" ? 704 : 512, 0.78);
      if (image.length > 31000) image = this.encode(448, 0.70);
      if (image.length > 31000) image = this.encode(320, 0.64);
      const message = JSON.stringify({ type: "frame", slot, id, image });
      if (message.length <= 32768) {
        this.socket.send(message);
        stats.wireBytes += message.length;
        stats.jpegBytes += (image.length - image.indexOf(",") - 1) * 3 / 4
          - (image.endsWith("==") ? 2 : image.endsWith("=") ? 1 : 0);
        this.lastEncoded = gray;
        this.lastAccepted = now;
        stats.accepted++;
      } else {
        stats.rejected++;
      }
    } else {
      stats.rejected++;
    }
    this.update(stats);
  }

  encode(maxSide, quality) {
    const { video, canvas, context, stats } = this;
    const scale = Math.min(1, maxSide / Math.max(video.videoWidth, video.videoHeight));
    canvas.width = Math.max(1, Math.round(video.videoWidth * scale));
    canvas.height = Math.max(1, Math.round(video.videoHeight * scale));
    context.drawImage(video, 0, 0, canvas.width, canvas.height);
    stats.encodedPixels += canvas.width * canvas.height;
    return canvas.toDataURL("image/jpeg", quality);
  }

  stop() {
    clearInterval(this.timer);
  }
}
