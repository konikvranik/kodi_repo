// ALSA vystup s tee do ringu + SW gainem (spec roles/player/v1:
// gain = (volume/100)^1.5, plynuly ramp). Blocking writei = backpressure
// pro PlayerRoleListener::on_audio_write. Struktura 1:1 podle
// examples/common/portaudio_sink.cpp (sendspin-cpp), ALSA varianta
// nasichu audio_proc.py. Tee: ring dostava identicky sample ve stejnem
// okamziku jako hw zapis => master timeline jedne.
#pragma once
#include <alsa/asoundlib.h>
#include <atomic>
#include <cstdint>
#include <functional>
#include <mutex>
#include <string>
#include <vector>

class AlsaSink {
public:
    using PlayedCb = std::function<void(uint32_t frames, int64_t finish_ts_us)>;

    AlsaSink() = default;
    ~AlsaSink() { close(); }

    // Otevre device (S16_LE interleaved, rate/channels dle streamu).
    bool configure(const std::string& device, uint32_t rate, uint8_t channels, uint8_t bits);
    void close();
    void close_locked_();
    bool configured();

    // Blokuje az do timeout_ms; vraci bajty prijate ALSA (cele framy).
    size_t write(const uint8_t* data, size_t length, uint32_t timeout_ms);

    void set_volume(uint8_t volume);
    void set_muted(bool muted);
    void set_played_callback(PlayedCb cb) {
        std::lock_guard<std::mutex> lock(cb_mu_);
        played_cb_ = std::move(cb);
    }

private:
    void update_target_();
    size_t apply_gain_(uint8_t* data, size_t len); // vraci startovni gain ulozeny pro debug

    std::mutex pcm_mu_;
    snd_pcm_t* pcm_ = nullptr;
    std::string device_;
    uint32_t rate_ = 48000;
    uint8_t channels_ = 2, bits_ = 16;
    snd_pcm_uframes_t period_frames_ = 240; // 5 ms @48k - jemna granularita blokace
    std::vector<uint8_t> staging_;

    std::mutex gain_mu_;
    double cur_gain_ = 1.0, target_gain_ = 1.0;
    uint8_t volume_ = 100;
    bool muted_ = false;

    std::mutex cb_mu_;
    PlayedCb played_cb_;
};
