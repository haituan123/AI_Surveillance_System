import 'dart:typed_data';

import 'package:app_flutter/core/app_settings.dart';
import 'package:app_flutter/models/security_models.dart';
import 'package:app_flutter/screens/surveillance_screen.dart';
import 'package:app_flutter/services/security_service.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

class _CountingSecurityService extends SecurityService {
  _CountingSecurityService()
    : super(client: MockClient((_) async => http.Response('[]', 200)));

  int frameCalls = 0;
  int statusCalls = 0;

  @override
  Future<List<CameraModel>> listCameras() async => const [
    CameraModel(id: 1, name: 'Test camera', source: '0', isActive: true),
  ];

  @override
  Future<SurveillanceStatusModel> surveillanceStatus() async {
    statusCalls += 1;
    return const SurveillanceStatusModel(
      state: 'running',
      running: true,
      cameraId: 1,
      sessionId: 1,
      framesProcessed: 10,
      fps: 25,
    );
  }

  @override
  Future<List<ZoneModel>> listZones(int cameraId) async => const [];

  @override
  Future<LatestAnalysisModel?> latestAnalysis() async => null;

  @override
  Future<Uint8List?> liveFrame() async {
    frameCalls += 1;
    return null;
  }
}

void main() {
  testWidgets('live polling pauses in video mode and resumes in live mode', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(1440, 900);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);

    final service = _CountingSecurityService();
    final settings = AppSettingsController();
    addTearDown(settings.dispose);
    await tester.pumpWidget(
      MaterialApp(
        home: AppSettingsScope(
          controller: settings,
          child: SurveillanceScreen(service: service),
        ),
      ),
    );
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 120));

    expect(service.frameCalls, greaterThan(1));
    expect(service.statusCalls, greaterThan(1));

    await tester.tap(find.text('Upload video'));
    await tester.pump();
    final pausedFrameCalls = service.frameCalls;
    final pausedStatusCalls = service.statusCalls;
    await tester.pump(const Duration(seconds: 1));

    expect(service.frameCalls, pausedFrameCalls);
    expect(service.statusCalls, pausedStatusCalls);

    await tester.tap(find.text('Live webcam'));
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 120));

    expect(service.frameCalls, greaterThan(pausedFrameCalls));
    expect(service.statusCalls, greaterThan(pausedStatusCalls));

    await tester.pumpWidget(const SizedBox.shrink());
  });
}
