/* Probe the real h3.c FFmpeg readers without loading weights or running Metal. */
#include "h3_ffmpeg.h"
#include <stdio.h>
#include <stdlib.h>

int main(int argc, char **argv) {
    if (argc != 3) return 64;
    float *pixels = NULL, *pcm = NULL;
    int frames = 0, samples = 0;
    char error[1024];
    if (!h3_ffmpeg_read_video_f32(argv[1], 16, 16, atoi(argv[2]),
                                 &pixels, &frames, error, sizeof(error))) {
        fprintf(stderr, "%s\n", error); return 1;
    }
    free(pixels);
    /* The same condition used by h3.c before encoding embedded audio. */
    if (frames * 32000 / 24 < 64000) {
        fprintf(stderr, "video soundtrack requires 2 seconds after frame-grid rounding; decoded %d frames\n", frames);
        return 2;
    }
    int max_samples = (frames * 32000 + 12) / 24;
    if (!h3_ffmpeg_read_audio_f32(argv[1], max_samples, 1,
                                 &pcm, &samples, error, sizeof(error))) {
        fprintf(stderr, "%s\n", error); return 3;
    }
    free(pcm);
    printf("{\"frames\":%d,\"audioSamples\":%d}\n", frames, samples);
    return 0;
}
