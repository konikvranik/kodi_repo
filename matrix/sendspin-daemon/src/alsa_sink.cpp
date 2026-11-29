#include "alsa_sink.h"


#include "sendspin/client.h"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <thread>

bool AlsaSink::configure(const std::string& device, uint32_t rate, uint8_t channels,
                         uint8_t bits) {
    std::lock_guard<std::mutex> lock(pcm_mu_);
    close_locked_();
    device_ = device;
    rate_ = rate;
    channels_ = channels;
    bits_ = bits;

    if (bits_ != 16) {
        std::fprintf(stderr, "alsa: nepodporovana bitova hloubka %u (jen S16_LE MVP)\n", bits_);
        return false;
    }

    // EBUSY retry: Kodi drzi normal device, dokud glue dance neprepne na
    // dummy (~1.2 s). Sink ceka v ramci okna (audio pak nastoupi na spravne
    // pozici - standardni chovani pozdniho clena groupy).
    int err = 0;
    for (int attempt = 0; attempt < 20; ++attempt) {
        err = snd_pcm_open(&pcm_, device_.c_str(), SND_PCM_STREAM_PLAYBACK, 0);
        if (err >= 0) break;
        if (attempt == 0) {
            std::fprintf(stderr, "alsa: open %s: %s (retry, cekam na dance)\n",
                         device_.c_str(), snd_strerror(err));
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(300));
    }
    if (err < 0) {
        std::fprintf(stderr, "alsa: open %s: %s (vyprsel retry)\n", device_.c_str(),
                     snd_strerror(err));
        return false;
    }

    snd_pcm_hw_params_t* hw;
    snd_pcm_hw_params_alloca(&hw);
    snd_pcm_hw_params_any(pcm_, hw);
    err = snd_pcm_hw_params_set_access(pcm_, hw, SND_PCM_ACCESS_RW_INTERLEAVED);
    if (err < 0) goto fail;
    err = snd_pcm_hw_params_set_format(pcm_, hw, SND_PCM_FORMAT_S16_LE);
    if (err < 0) goto fail;
    err = snd_pcm_hw_params_set_channels(pcm_, hw, channels_);
    if (err < 0) goto fail;
    // bez soft resampleru - presna rate (analogie direct ALSA z 0.3.x)
    snd_pcm_hw_params_set_rate_resample(pcm_, hw, 0);
    err = snd_pcm_hw_params_set_rate_near(pcm_, hw, &rate_, 0);
    if (err < 0) goto fail;
    err = snd_pcm_hw_params_set_period_size_near(pcm_, hw, &period_frames_, 0);
    if (err < 0) goto fail;
    err = snd_pcm_hw_params(pcm_, hw);
    if (err < 0) goto fail;

    err = snd_pcm_prepare(pcm_);
    if (err < 0) goto fail;

    std::fprintf(stderr, "alsa: %s otevren (%u Hz, %u ch, S16, period %u)\n", device_.c_str(),
                 rate_, channels_, period_frames_);
    return true;

fail:
    std::fprintf(stderr, "alsa: hw params %s: %s\n", device_.c_str(), snd_strerror(err));
    snd_pcm_close(pcm_);
    pcm_ = nullptr;
    return false;
}

void AlsaSink::close_locked_() {
    if (pcm_) {
        snd_pcm_drop(pcm_);
        snd_pcm_close(pcm_);
        pcm_ = nullptr;
        std::fprintf(stderr, "alsa: %s zavren\n", device_.c_str());
    }
}

void AlsaSink::close() {
    std::lock_guard<std::mutex> lock(pcm_mu_);
    close_locked_();
}

bool AlsaSink::configured() {
    std::lock_guard<std::mutex> lock(pcm_mu_);
    return pcm_ != nullptr;
}

void AlsaSink::set_volume(uint8_t volume) {
    std::lock_guard<std::mutex> lock(gain_mu_);
    volume_ = volume > 100 ? 100 : volume;
    update_target_();
}

void AlsaSink::set_muted(bool muted) {
    std::lock_guard<std::mutex> lock(gain_mu_);
    muted_ = muted;
    update_target_();
}

void AlsaSink::update_target_() {
    // spec roles/player/v1: gain = (volume/100)^1.5
    target_gain_ = (muted_ || volume_ == 0)
                       ? 0.0
                       : std::pow((double)volume_ / 100.0, 1.5);
}

size_t AlsaSink::write(const uint8_t* data, size_t length, uint32_t timeout_ms) {
    std::lock_guard<std::mutex> lock(pcm_mu_);
    if (!pcm_) {
        // Bez deviceu (dance okno / stream start) konzumuj v REALNEM case a
        // hlas odehrani - jinak server forwarduje celou doprednou zasobu,
        // inbound ring se zadusi a spojeni spadne ("ring pinned").
        const unsigned bpf = channels_ * (bits_ / 8);
        const uint32_t frames = (uint32_t)(length / bpf);
        if (frames > 0 && rate_ > 0) {
            std::this_thread::sleep_for(std::chrono::microseconds(
                (int64_t)((double)frames * 1e6 / (double)rate_)));
            PlayedCb cb;
            {
                std::lock_guard<std::mutex> lock(cb_mu_);
                cb = played_cb_;
            }
            if (cb) cb(frames, sendspin::SendspinClient::now_us());
        }
        return length;
    }
    const unsigned bpf = channels_ * (bits_ / 8);
    const size_t total_frames = length / bpf;

    // staging kopie s gain rampem (lib buffer nemenime)
    staging_.resize(length);
    {
        std::lock_guard<std::mutex> lock(gain_mu_);
        const double from = cur_gain_, to = target_gain_;
        auto* s = reinterpret_cast<int16_t*>(staging_.data());
        auto* d = reinterpret_cast<const int16_t*>(data);
        const size_t n = length / 2;
        for (size_t i = 0; i < n; ++i) {
            const double g = from + (to - from) * (double)i / (double)n;
            double v = (double)d[i] * g;
            if (v > 32767.0) v = 32767.0;
            if (v < -32768.0) v = -32768.0;
            s[i] = (int16_t)std::lround(v);
        }
        cur_gain_ = to;
    }

    auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(timeout_ms);
    size_t pos = 0;
    while (pos < length) {
        const snd_pcm_uframes_t avail_frames = (snd_pcm_uframes_t)((length - pos) / bpf);
        const snd_pcm_uframes_t to_write =
            std::min<snd_pcm_uframes_t>(avail_frames, period_frames_);
        snd_pcm_sframes_t n = snd_pcm_writei(pcm_, staging_.data() + pos, to_write);
        if (n == -EPIPE) {
            std::fprintf(stderr, "alsa: underrun - prepare\n");
            snd_pcm_prepare(pcm_);
            continue;
        }
        if (n == -ESTRPIPE) {
            int tries = 0;
            while ((n = snd_pcm_resume(pcm_)) == -EAGAIN && tries++ < 100) {
                std::this_thread::sleep_for(std::chrono::milliseconds(10));
            }
            snd_pcm_prepare(pcm_);
            continue;
        }
        if (n < 0) {
            std::fprintf(stderr, "alsa: writei: %s\n", snd_strerror((int)n));
            break;
        }
        pos += (size_t)n * bpf;
        if (pos < length && std::chrono::steady_clock::now() >= deadline) {
            break;
        }
    }

    const uint32_t frames = (uint32_t)(pos / bpf);
    if (frames > 0) {
        PlayedCb cb;
        {
            std::lock_guard<std::mutex> lock(cb_mu_);
            cb = played_cb_;
        }
        if (cb) {
            snd_pcm_sframes_t delay = 0;
            if (snd_pcm_delay(pcm_, &delay) != 0 || delay < 0) delay = 0;
            const int64_t now = sendspin::SendspinClient::now_us();
            const int64_t finish =
                now + (int64_t)((double)delay * 1e6 / (double)rate_);
            cb(frames, finish);
        }
    }
    return pos;
}
