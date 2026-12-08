import 'dart:async';
import 'package:flutter/material.dart';
import 'package:media_kit/media_kit.dart';
import 'package:media_kit_video/media_kit_video.dart';
import '../models/security_models.dart';

/// Shared geometry for the video and AI boxes, including letterboxing.
Rect uploadedVideoRect(Size canvas, Size source) => Alignment.center.inscribe(
  applyBoxFit(BoxFit.contain, source, canvas).destination,
  Offset.zero & canvas,
);

Rect uploadedBoxRect(Size canvas, Size source, AnalysisBoundingBoxModel box) {
  final video = uploadedVideoRect(canvas, source);
  return Rect.fromLTRB(
    video.left + box.x1 / source.width * video.width,
    video.top + box.y1 / source.height * video.height,
    video.left + box.x2 / source.width * video.width,
    video.top + box.y2 / source.height * video.height,
  ).intersect(video);
}

/// Injectable playback boundary keeps widget tests independent of native codecs.
abstract class UploadedPlayback {
  Widget view();
  Stream<Duration> get positions;
  Stream<Duration> get durations;
  Stream<bool> get playing;
  Stream<bool> get buffering;
  Stream<bool> get completed;
  Stream<String> get errors;
  Future<void> open(String url);
  Future<void> toggle();
  Future<void> seek(Duration position);
  Future<void> dispose();
}

class MediaKitUploadedPlayback implements UploadedPlayback {
  final Player player = Player();
  late final VideoController controller = VideoController(player);
  @override
  Widget view() => Video(
    controller: controller,
    fit: BoxFit.contain,
    controls: NoVideoControls,
  );
  @override
  Stream<Duration> get positions => player.stream.position;
  @override
  Stream<Duration> get durations => player.stream.duration;
  @override
  Stream<bool> get playing => player.stream.playing;
  @override
  Stream<bool> get buffering => player.stream.buffering;
  @override
  Stream<bool> get completed => player.stream.completed;
  @override
  Stream<String> get errors => player.stream.error;
  @override
  Future<void> open(String url) => player.open(Media(url));
  @override
  Future<void> toggle() => player.playOrPause();
  @override
  Future<void> seek(Duration position) => player.seek(position);
  @override
  Future<void> dispose() => player.dispose();
}

class UploadedVideoPlayer extends StatefulWidget {
  const UploadedVideoPlayer({
    super.key,
    required this.url,
    required this.state,
    required this.onPosition,
    this.analysis,
    this.playbackFactory,
  });
  final String url;
  final String state;
  final ValueChanged<Duration> onPosition;
  final UploadedVideoAnalysisModel? analysis;
  final UploadedPlayback Function()? playbackFactory;
  @override
  State<UploadedVideoPlayer> createState() => UploadedVideoPlayerState();
}

class UploadedVideoPlayerState extends State<UploadedVideoPlayer> {
  Future<void> seekTo(Duration position) =>
      _control(() => _playback.seek(position));

  late final UploadedPlayback _playback;
  final List<StreamSubscription<dynamic>> _subscriptions = [];
  Duration _position = Duration.zero, _duration = Duration.zero;
  bool _loading = true,
      _buffering = false,
      _playing = false,
      _completed = false;
  bool _closed = false;
  String? _error;

  @override
  void initState() {
    super.initState();
    _playback = widget.playbackFactory?.call() ?? MediaKitUploadedPlayback();
    _subscriptions.addAll([
      _playback.positions.listen((value) {
        if (mounted) {
          setState(() => _position = value);
          widget.onPosition(value);
        }
      }),
      _playback.durations.listen((value) {
        if (mounted) setState(() => _duration = value);
      }),
      _playback.playing.listen((value) {
        if (mounted) setState(() => _playing = value);
      }),
      _playback.buffering.listen((value) {
        if (mounted) setState(() => _buffering = value);
      }),
      _playback.completed.listen((value) {
        if (mounted) setState(() => _completed = value);
      }),
      _playback.errors.listen((value) {
        if (mounted && value.isNotEmpty) {
          setState(
            () => _error =
                'Video content is unavailable or cannot be played. Clear it and upload again.',
          );
        }
      }),
    ]);
    _open();
  }

  Future<void> _open() async {
    try {
      await _playback.open(widget.url);
    } catch (_) {
      if (mounted) {
        setState(
          () => _error = 'Video content is unavailable or cannot be played.',
        );
      }
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> close() async {
    if (_closed) return;
    _closed = true;
    for (final subscription in _subscriptions) {
      await subscription.cancel();
    }
    await _playback.dispose(); // VideoController lifetime follows its Player.
  }

  Future<void> _control(Future<void> Function() operation) async {
    try {
      await operation();
    } catch (_) {
      if (mounted && !_closed) {
        setState(
          () => _error =
              'Playback was interrupted. Clear the video and upload again.',
        );
      }
    }
  }

  @override
  void dispose() {
    unawaited(close());
    super.dispose();
  }

  String _time(Duration value) =>
      '${value.inMinutes}:${(value.inSeconds % 60).toString().padLeft(2, '0')}';

  @override
  Widget build(BuildContext context) {
    final analysis = widget.analysis;
    final suitable = analysis?.isSuitable(_position) == true;
    final stateText = switch (widget.state) {
      'queued' => 'Waiting for backend registration',
      'running' => 'Video ready • AI processing independently',
      'failed' => 'AI analysis failed • video playback remains available',
      'cancelled' => 'AI analysis cancelled',
      _ => 'AI analysis complete',
    };
    return Card(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Padding(
            padding: const EdgeInsets.all(12),
            child: Text('Video preview • $stateText'),
          ),
          AspectRatio(
            aspectRatio: 16 / 9,
            child: ColoredBox(
              color: Colors.black,
              child: Stack(
                fit: StackFit.expand,
                children: [
                  _playback.view(),
                  if (suitable)
                    IgnorePointer(
                      child: CustomPaint(painter: _UploadedOverlay(analysis!)),
                    ),
                  if (_loading || _buffering)
                    const Center(child: CircularProgressIndicator()),
                  if (_error != null)
                    Center(
                      child: Container(
                        color: Colors.black87,
                        padding: const EdgeInsets.all(12),
                        child: Text(
                          _error!,
                          style: const TextStyle(color: Colors.white),
                        ),
                      ),
                    ),
                ],
              ),
            ),
          ),
          Row(
            children: [
              IconButton(
                tooltip: _playing ? 'Pause' : 'Play',
                onPressed: _error == null
                    ? () => _control(() async {
                        if (_completed) await _playback.seek(Duration.zero);
                        await _playback.toggle();
                      })
                    : null,
                icon: Icon(_playing ? Icons.pause : Icons.play_arrow),
              ),
              Expanded(
                child: Slider(
                  value: _position.inMilliseconds.toDouble().clamp(
                    0,
                    _duration.inMilliseconds.toDouble(),
                  ),
                  max: _duration.inMilliseconds > 0
                      ? _duration.inMilliseconds.toDouble()
                      : 1,
                  onChanged: _duration > Duration.zero
                      ? (value) {
                          final position = Duration(
                            milliseconds: value.round(),
                          );
                          setState(() => _position = position);
                          widget.onPosition(position);
                          unawaited(_control(() => _playback.seek(position)));
                        }
                      : null,
                ),
              ),
              Padding(
                padding: const EdgeInsets.all(8),
                child: Text('${_time(_position)} / ${_time(_duration)}'),
              ),
            ],
          ),
          Padding(
            padding: const EdgeInsets.all(12),
            child: Text(
              suitable
                  ? 'AI at ${analysis!.timestampSeconds.toStringAsFixed(1)}s${analysis.actionLabels.isEmpty ? '' : ' • ${analysis.actionLabels.join(', ')}'}'
                  : 'AI result not yet available for this playback position',
            ),
          ),
        ],
      ),
    );
  }
}

class _UploadedOverlay extends CustomPainter {
  _UploadedOverlay(this.analysis);
  final UploadedVideoAnalysisModel analysis;
  @override
  void paint(Canvas canvas, Size size) {
    final frame = analysis.frame;
    if (frame.width <= 0 || frame.height <= 0) return;
    final source = Size(frame.width.toDouble(), frame.height.toDouble());
    void box(AnalysisBoundingBoxModel bounds, String label, Color color) {
      final rect = uploadedBoxRect(size, source, bounds);
      canvas.drawRect(
        rect,
        Paint()
          ..color = color
          ..style = PaintingStyle.stroke
          ..strokeWidth = 2,
      );
      final text = TextPainter(
        text: TextSpan(
          text: label,
          style: TextStyle(
            color: color,
            backgroundColor: Colors.black87,
            fontSize: 12,
          ),
        ),
        textDirection: TextDirection.ltr,
      )..layout(maxWidth: 220);
      text.paint(
        canvas,
        Offset(
          rect.left,
          rect.top.clamp(0, (size.height - text.height).clamp(0, size.height)),
        ),
      );
    }

    for (final track in frame.tracks) {
      box(
        track.boundingBox,
        track.memberName ?? '${track.status} #${track.trackId}',
        Colors.lightGreenAccent,
      );
    }
    for (final object in analysis.objects.take(8)) {
      if (object['bounding_box'] is Map<String, dynamic>) {
        box(
          AnalysisBoundingBoxModel.fromJson(
            object['bounding_box'] as Map<String, dynamic>,
          ),
          object['label'] as String,
          Colors.amber,
        );
      }
    }
    for (final threat in analysis.threats.take(4)) {
      if (threat['bounding_box'] is Map<String, dynamic>) {
        box(
          AnalysisBoundingBoxModel.fromJson(
            threat['bounding_box'] as Map<String, dynamic>,
          ),
          threat['threat_type'] as String,
          Colors.redAccent,
        );
      }
    }
  }

  @override
  bool shouldRepaint(covariant _UploadedOverlay oldDelegate) =>
      oldDelegate.analysis != analysis;
}
