import 'dart:async';
import 'dart:typed_data';
import 'package:app_flutter/core/app_settings.dart';
import 'package:app_flutter/models/security_models.dart';
import 'package:app_flutter/screens/surveillance_screen.dart';
import 'package:app_flutter/services/security_service.dart';
import 'package:app_flutter/widgets/uploaded_video_player.dart';
import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

class FakePlayback implements UploadedPlayback {
  int opens = 0, disposals = 0;
  final position = StreamController<Duration>.broadcast();
  final duration = StreamController<Duration>.broadcast();
  final error = StreamController<String>.broadcast();
  final completion = StreamController<bool>.broadcast();
  final opening = Completer<void>();
  @override
  Widget view() => const ColoredBox(color: Colors.black);
  @override
  Stream<Duration> get positions => position.stream;
  @override
  Stream<Duration> get durations => duration.stream;
  @override
  Stream<bool> get playing => const Stream.empty();
  @override
  Stream<bool> get buffering => const Stream.empty();
  @override
  Stream<bool> get completed => completion.stream;
  @override
  Stream<String> get errors => error.stream;
  @override
  Future<void> open(String url) {
    opens++;
    return opening.future;
  }

  @override
  Future<void> toggle() async {}
  @override
  Future<void> seek(Duration value) async {
    position.add(value);
  }

  @override
  Future<void> dispose() async {
    disposals++;
    await position.close();
    await duration.close();
    await error.close();
    await completion.close();
  }
}

class PickVideo extends FilePicker {
  @override
  Future<FilePickerResult?> pickFiles({
    String? dialogTitle,
    String? initialDirectory,
    FileType type = FileType.any,
    List<String>? allowedExtensions,
    dynamic onFileLoading,
    bool allowCompression = true,
    int compressionQuality = 30,
    bool allowMultiple = false,
    bool withData = false,
    bool withReadStream = false,
    bool lockParentWindow = false,
    bool readSequential = false,
  }) async => FilePickerResult([
    PlatformFile(
      name: 'test.mp4',
      size: 3,
      bytes: Uint8List.fromList([1, 2, 3]),
    ),
  ]);
}

const status =
    '{"job_id":"job-1","filename":"test.mp4","state":"running",'
    '"persistent":false,"processed_frames":1,"processing_fps":2.0}';

void main() {
  test('contain-fit maps boxes through letterboxing and pillarboxing', () {
    const box = AnalysisBoundingBoxModel(x1: 0, y1: 0, x2: 100, y2: 100);
    expect(
      uploadedBoxRect(const Size(200, 100), const Size(100, 100), box),
      const Rect.fromLTRB(50, 0, 150, 100),
    );
    expect(
      uploadedBoxRect(const Size(100, 200), const Size(100, 100), box),
      const Rect.fromLTRB(0, 50, 100, 150),
    );
  });

  test('content URL and analysis parsing, empty result, stale guard', () async {
    final service = SecurityService(
      baseUrl: 'http://test',
      client: MockClient((request) async {
        expect(request.url.path, '/video-analysis/job-1/analysis');
        expect(request.url.queryParameters['timestamp_seconds'], '1.500');
        return http.Response(
          '{"timestamp_seconds":1.25,"frame_index":30,"width":640,"height":480,'
          '"tracks":[],"objects":[{"label":"backpack"}],"threats":[],"action_labels":["fighting"]}',
          200,
        );
      }),
    );
    expect(
      service.videoContentUrl('job-1'),
      'http://test/video-analysis/job-1/content',
    );
    final analysis = (await service.videoAnalysis(
      'job-1',
      const Duration(milliseconds: 1500),
    ))!;
    expect(analysis.objects.single['label'], 'backpack');
    expect(analysis.actionLabels, ['fighting']);
    expect(analysis.isSuitable(const Duration(milliseconds: 1500)), isTrue);
    expect(analysis.isSuitable(Duration.zero), isFalse);
    expect(analysis.isSuitable(const Duration(seconds: 3)), isFalse);
    final empty = SecurityService(
      client: MockClient((_) async => http.Response('', 404)),
    );
    expect(await empty.videoAnalysis('missing', Duration.zero), isNull);
  });

  testWidgets('player survives metadata rebuilds and shows states/errors', (
    tester,
  ) async {
    final player = FakePlayback();
    int factories = 0;
    Widget page(String state) => MaterialApp(
      home: Scaffold(
        body: SingleChildScrollView(
          child: UploadedVideoPlayer(
            url: 'http://test/video',
            state: state,
            onPosition: (_) {},
            playbackFactory: () {
              factories++;
              return player;
            },
          ),
        ),
      ),
    );
    await tester.pumpWidget(page('queued'));
    expect(
      find.textContaining('Waiting for backend registration'),
      findsOneWidget,
    );
    expect(find.byType(CircularProgressIndicator), findsOneWidget);
    player.opening.complete();
    await tester.pump();
    await tester.pumpWidget(page('running'));
    expect(find.textContaining('AI processing independently'), findsOneWidget);
    await tester.pumpWidget(page('failed'));
    expect(find.textContaining('AI analysis failed'), findsOneWidget);
    expect(factories, 1);
    expect(player.opens, 1);
    player.error.add('404');
    await tester.pump();
    await tester.pump();
    expect(find.textContaining('Video content is unavailable'), findsOneWidget);
    await tester.pumpWidget(const SizedBox());
    await tester.runAsync(() async {
      await Future<void>.delayed(const Duration(milliseconds: 10));
    });
    expect(player.disposals, 1);
  });

  testWidgets('upload polling uses only metadata and deletion closes player', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(1440, 1200);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    FilePicker.platform = PickVideo();
    final requests = <String>[];
    final timestamps = <String?>[];
    int deletes = 0;
    final player = FakePlayback()..opening.complete();
    final replacement = FakePlayback()..opening.complete();
    int factories = 0;
    final service = SecurityService(
      baseUrl: 'http://test',
      client: MockClient((request) async {
        requests.add(request.url.path);
        if (request.url.path == '/cameras') return http.Response('[]', 200);
        if (request.url.path == '/surveillance/status') {
          return http.Response(
            '{"state":"idle","running":false,"frames_processed":0,"fps":0}',
            200,
          );
        }
        if (request.method == 'DELETE') {
          deletes++;
          return http.Response('{}', deletes == 1 ? 503 : 200);
        }
        if (request.url.path.endsWith('/analysis')) {
          timestamps.add(request.url.queryParameters['timestamp_seconds']);
          return http.Response('', 404);
        }
        if (request.url.path.endsWith('/results')) {
          return http.Response(
            '{"state":"running","persistent":false,"summary":{"known_events":0,"unknown_events":0},"events":[]}',
            200,
          );
        }
        return http.Response(status, 200);
      }),
    );
    await tester.pumpWidget(
      AppSettingsScope(
        controller: AppSettingsController(),
        child: MaterialApp(
          home: Scaffold(
            body: SurveillanceScreen(
              service: service,
              uploadedPlaybackFactory: () {
                factories++;
                return factories == 1 ? player : replacement;
              },
            ),
          ),
        ),
      ),
    );
    await tester.pumpAndSettle();
    await tester.tap(find.text('Upload video'));
    await tester.pump();
    expect(find.textContaining('Choose a video to begin'), findsOneWidget);
    await tester.tap(find.text('Choose video'));
    await tester.pump();
    for (var i = 0; i < 4; i++) {
      await tester.pump(const Duration(milliseconds: 700));
      await tester.pump();
    }
    expect(factories, 1);
    player.position.add(const Duration(seconds: 5));
    player.completion.add(true);
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 700));
    await tester.pump();
    expect(timestamps, contains('5.000'));
    expect(deletes, 0); // Playback completion does not cancel AI processing.
    expect(requests.where((path) => path.endsWith('/frame')), isEmpty);
    expect(
      requests.where((path) => path.endsWith('/analysis')).length,
      greaterThan(1),
    );
    await tester.tap(find.text('Cancel analysis'));
    await tester.pump();
    await tester.runAsync(() async {
      await Future<void>.delayed(const Duration(milliseconds: 10));
    });
    await tester.pump(const Duration(milliseconds: 100));
    expect(player.disposals, 1);
    expect(factories, 2); // Failed delete must reopen a fresh player.
    await tester.tap(find.text('Cancel analysis'));
    await tester.pump();
    await tester.runAsync(() async {
      await Future<void>.delayed(const Duration(milliseconds: 10));
    });
    await tester.pump(const Duration(milliseconds: 100));
    expect(replacement.disposals, 1);
    expect(find.byType(UploadedVideoPlayer), findsNothing);
    await tester.pumpWidget(const SizedBox());
  });
}
