class PCM24Capture extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.targetRate = options.processorOptions?.targetRate === 16000 ? 16000 : 24000;
    this.packetSamples = this.targetRate / 50;
    this.sequence = 0;
    this.echoStride = Math.round(sampleRate / 2000);
    this.echoTick = 0;
    this.echoPosition = 0;
    this.reference = new Float32Array(640);
    this.echoInput = new Float32Array(40);
    this.echoCount = 0;
    this.referenceAge = this.reference.length;
    this.phase = 0;
    this.area = 0;
    this.resetPacket();
  }

  resetPacket() {
    this.packet = new ArrayBuffer(this.packetSamples * 2);
    this.view = new DataView(this.packet);
    this.index = 0;
    this.energy = 0;
    this.peak = 0;
    this.echoCount = 0;
  }

  echoScore() {
    const count = this.echoCount;
    let micEnergy = 0;
    for (let i = 0; i < count; i++) micEnergy += this.echoInput[i] ** 2;
    if (count < 30 || micEnergy < 0.00004 || this.referenceAge >= this.reference.length) return 0;
    let best = 0;
    for (let lag = 0; lag <= 500; lag++) {
      let energy = 0;
      let cross = 0;
      let index = (this.echoPosition - count - lag + this.reference.length) % this.reference.length;
      for (let i = 0; i < count; i++) {
        const ref = this.reference[index];
        energy += ref * ref;
        cross += this.echoInput[i] * ref;
        if (++index === this.reference.length) index = 0;
      }
      if (energy > 0.0001) best = Math.max(best, Math.abs(cross) / Math.sqrt(energy * micEnergy));
    }
    return best;
  }

  process(inputs) {
    const input = inputs[0]?.[0];
    const reference = inputs[1]?.[0];
    if (!input) return true;
    for (let i = 0; i < input.length; i++) {
      if (++this.echoTick >= this.echoStride) {
        this.echoTick = 0;
        const ref = reference?.[i] || 0;
        this.reference[this.echoPosition] = ref;
        this.referenceAge = Math.abs(ref) > 0.002 ? 0 : this.referenceAge + 1;
        this.echoPosition = (this.echoPosition + 1) % this.reference.length;
        if (this.echoCount < this.echoInput.length) this.echoInput[this.echoCount++] = input[i];
      }
      this.peak = Math.max(this.peak, Math.abs(input[i]));
      let remaining = this.targetRate;
      while (remaining > 0) {
        const weight = Math.min(remaining, sampleRate - this.phase);
        this.area += input[i] * weight;
        this.phase += weight;
        remaining -= weight;
        if (this.phase !== sampleRate) continue;
        const sample = Math.max(-1, Math.min(1, this.area / sampleRate));
        this.view.setInt16(this.index * 2, sample * (sample < 0 ? 32768 : 32767), true);
        this.energy += sample * sample;
        this.phase = this.area = 0;
        if (++this.index === this.packetSamples) {
          this.port.postMessage({
            pcm: this.packet,
            rms: Math.sqrt(this.energy / this.packetSamples),
            peak: this.peak,
            echo: this.echoScore(),
            sequence: ++this.sequence,
            time: (currentFrame + i + 1) / sampleRate,
          }, [this.packet]);
          this.resetPacket();
        }
      }
    }
    return true;
  }
}

registerProcessor("pcm24-capture", PCM24Capture);
