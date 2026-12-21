// CPU blockout renderer. World units are metres, Y is up, camera looks along
// +Z.
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdio>
#include <iostream>
#include <string>
#include <vector>

struct Point {
  double x, y, z;
};
Point operator+(Point a, Point b) { return {a.x + b.x, a.y + b.y, a.z + b.z}; }
Point operator-(Point a, Point b) { return {a.x - b.x, a.y - b.y, a.z - b.z}; }
Point operator*(Point a, double s) { return {a.x * s, a.y * s, a.z * s}; }
Point mix(Point a, Point b, double t) { return a + (b - a) * t; }
struct Item {
  std::string kind;
  Point start, end;
  double begin, finish;
  int color;
};
struct Pixel {
  unsigned char r, g, b;
};
static_assert(sizeof(Pixel) == 3, "FFmpeg expects packed RGB pixels");
struct Screen {
  double x, y;
};
struct Face {
  std::array<Screen, 4> p;
  Pixel color;
  double depth;
};

class Frame {
public:
  int w, h;
  Point eye;
  double tilt, focal;
  std::vector<Pixel> pixels;
  std::vector<Face> faces;
  Frame(int width, int height) : w(width), h(height), pixels(w * h) {}
  void box(Point pos, Point size, int color) {
    static constexpr int sides[][4] = {{0, 1, 3, 2}, {4, 6, 7, 5},
                                       {0, 2, 6, 4}, {1, 5, 7, 3},
                                       {2, 3, 7, 6}, {0, 4, 5, 1}};
    static constexpr double shades[] = {0.91, 0.7, 0.72, 0.81, 1.0, 0.62};
    Screen projected[8];
    double depths[8];
    for (int i = 0; i < 8; ++i) {
      Point v = pos - eye +
                Point{(i & 1 ? .5 : -.5) * size.x, (i & 2 ? 1. : 0.) * size.y,
                      (i & 4 ? .5 : -.5) * size.z};
      depths[i] = v.z * std::cos(tilt) + v.y * std::sin(tilt);
      if (depths[i] < 0.05)
        return;
      projected[i] = {
          w * .5 + focal * v.x / depths[i],
          h * .5 - focal * (v.y * std::cos(tilt) - v.z * std::sin(tilt)) /
                       depths[i]};
    }
    for (int s = 0; s < 6; ++s) {
      Face f{};
      for (int j = 0; j < 4; ++j) {
        int i = sides[s][j];
        f.p[j] = projected[i];
        f.depth += depths[i] * .25;
      }
      auto channel = [&](int shift) {
        return static_cast<unsigned char>(((color >> shift) & 255) * shades[s]);
      };
      f.color = {channel(16), channel(8), channel(0)};
      faces.push_back(f);
    }
  }
  void paint() {
    std::fill(pixels.begin(), pixels.end(), Pixel{170, 193, 204});
    std::stable_sort(
        faces.begin(), faces.end(),
        [](const Face &a, const Face &b) { return a.depth > b.depth; });
    for (const Face &f : faces) {
      double low = h, high = 0;
      for (auto p : f.p) {
        low = std::min(low, p.y);
        high = std::max(high, p.y);
      }
      for (int y = std::max(0, int(std::ceil(low - .5)));
           y < std::min(h, int(std::ceil(high - .5))); ++y) {
        double left = w, right = 0, scan = y + .5;
        for (int i = 0; i < 4; ++i) {
          auto a = f.p[i], b = f.p[(i + 1) % 4];
          if ((a.y > scan) == (b.y > scan))
            continue;
          double x = a.x + (scan - a.y) * (b.x - a.x) / (b.y - a.y);
          left = std::min(left, x);
          right = std::max(right, x);
        }
        int from = std::max(0, int(std::ceil(left - .5))),
            to = std::min(w, int(std::ceil(right - .5)));
        if (from < to)
          std::fill(pixels.begin() + y * w + from, pixels.begin() + y * w + to,
                    f.color);
      }
    }
    faces.clear();
  }
};

std::istream &operator>>(std::istream &in, Point &p) {
  return in >> p.x >> p.y >> p.z;
}
void draw(Frame &f, const Item &obj, double time) {
  double t = std::clamp((time - obj.begin) / (obj.finish - obj.begin), 0., 1.);
  Point p = mix(obj.start, obj.end, t * t * (3 - 2 * t));
  auto box = [&](Point offset, Point size, int color) {
    f.box(p + offset, size, color);
  };
  int c = obj.color;
  if (obj.kind == "person" || obj.kind == "reach") {
    bool walking =
        std::abs(obj.end.x - obj.start.x) + std::abs(obj.end.z - obj.start.z) >
        .1;
    double stride = walking ? .16 * std::sin(t * 8 * 3.14159) : 0.;
    for (int side : {-1, 1}) {
      box({side * .115, 0, side * stride}, {.18, .78, .23}, 0x384452);
      box({side * .30, obj.kind == "reach" ? 1.24 : .79, -.035},
          {.13, .59, .16}, 0xb78e70);
    }
    box({0, .74, 0}, {.49, .68, .31}, c);
    box({0, 1.43, 0}, {.29, .32, .29}, 0xc59c7e);
    box({0, 1.70, 0}, {.30, .09, .30}, 0x493e39);
  } else if (obj.kind == "ladder" || obj.kind == "unfold") {
    double spread = obj.kind == "unfold" ? .08 + .34 * t : .42;
    for (int i = 0; i < 8; ++i) {
      for (int side : {-1, 1})
        for (int leg : {-1, 1})
          box({side * .34, i * .17, leg * spread * (1 - i / 8.)},
              {.06, .18, .07}, c);
      if (i % 2 == 1)
        box({0, i * .17, -spread * (1 - i / 8.)}, {.71, .055, .15}, 0xc3c8cb);
    }
  } else if (obj.kind == "door") {
    box({0, 0, 0}, {1.16, 2.25, .15}, 0xf1e6cf);
    box({0, 0, -.10}, {.95, 2.12, .08}, c);
  } else if (obj.kind == "van") {
    box({0, .31, 0}, {1.8, 1.55, 3.5}, c);
    box({0, 1.12, -1.77}, {1.58, .58, .05}, 0x415e6f);
    for (int side : {-1, 1})
      for (int axle : {-1, 1})
        box({side * .87, 0, axle * 1.1}, {.23, .46, .5}, 0x30373b);
  } else if (obj.kind == "wall")
    box({0, 0, 0}, {12, 3, .14}, c);
  else if (obj.kind == "floor" || obj.kind == "ceiling") {
    for (int i = 0; i < 12; ++i)
      box({0, obj.kind == "floor" ? -.08 : 0., i * .75 - 4.5}, {14, .08, .75},
          c);
  } else if (obj.kind == "bed") {
    box({0, 0, 0}, {1.8, .46, 2.2}, 0x765b47);
    box({0, .46, 0}, {1.83, .20, 2.24}, c);
  } else if (obj.kind == "alarm")
    box({0, 0, 0}, {.26, .09, .26}, c);
  else
    box({0, 0, 0}, {.48, .3, .3}, c);
}

// Hold each authored pose, with a brief dissolve into the next pose.
int panels(int w, int h, int frames, int count) {
  if (w < 2 || w > 1280 || h < 2 || h > 1280 || frames < 1 || frames > 3600 ||
      count < 1 || count > 10)
    return 2;
  size_t bytes = size_t(w) * h * 3;
  std::vector<unsigned char> images(bytes * count), blended(bytes);
  if (std::fread(images.data(), bytes, count, stdin) != size_t(count))
    return 2;
  for (int i = 0; i < frames; ++i) {
    double position = double(i) * count / frames;
    int index = int(position);
    const auto *source = images.data() + bytes * index;
    double alpha = (position - index - .76) / .24;
    if (alpha > 0 && index + 1 < count) {
      const auto *next = source + bytes;
      for (size_t j = 0; j < bytes; ++j)
        blended[j] = std::lround(source[j] + (next[j] - source[j]) * alpha);
      source = blended.data();
    }
    if (std::fwrite(source, 1, bytes, stdout) != bytes)
      return 1;
  }
  return 0;
}

int main(int argc, char **argv) {
  if (argc == 6 && std::string(argv[1]) == "panels")
    return panels(std::stoi(argv[2]), std::stoi(argv[3]), std::stoi(argv[4]),
                  std::stoi(argv[5]));
  int w, h, n, count;
  Point eye0, eye1;
  double a, b;
  if (!(std::cin >> w >> h >> n >> eye0 >> eye1 >> a >> b >> count))
    return 2;
  Frame frame(w, h);
  std::vector<Item> items(count);
  for (auto &o : items)
    if (!(std::cin >> o.kind >> o.start >> o.end >> o.begin >> o.finish >>
          o.color))
      return 2;
  for (int i = 0; i < n; ++i) {
    double t = double(i) / std::max(1, n - 1);
    frame.eye = mix(eye0, eye1, t);
    frame.tilt = (a + (b - a) * t) * 3.14159265 / 180.;
    frame.focal = frame.h * 1.12;
    for (const auto &o : items)
      draw(frame, o, t);
    frame.paint();
    if (std::fwrite(frame.pixels.data(), sizeof(Pixel), frame.pixels.size(),
                    stdout) != frame.pixels.size())
      return 1;
  }
  return 0;
}
