import 'dart:async';

import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart' hide Text;
import 'package:media_kit/media_kit.dart';
import 'package:media_kit_video/media_kit_video.dart';
import 'package:flutter/services.dart';

import '../core/app_localization.dart';
import '../core/app_settings.dart';
import '../core/api_config.dart';
import '../core/timestamp_formatter.dart';
import '../models/qa_models.dart';
import '../models/security_models.dart';
import '../services/qa_service.dart';
import '../services/security_service.dart';
import '../theme/app_tokens.dart';
import '../widgets/localized_text.dart';

class VideoQAScreen extends StatefulWidget {
  const VideoQAScreen({super.key, this.qaService, this.securityService});

  final QAService? qaService;
  final SecurityService? securityService;

  @override
  State<VideoQAScreen> createState() => _VideoQAScreenState();
}

class _VideoQAScreenState extends State<VideoQAScreen> {
  static const _textScaleBoost = 1.12;
  static const _liveScope = 'live';

  late final QAService _qaService = widget.qaService ?? QAService();
  late final SecurityService _securityService =
      widget.securityService ?? SecurityService();
  final TextEditingController _questionController = TextEditingController();
  final ScrollController _scrollController = ScrollController();

  List<QAConversationModel> _conversations = [];
  QAConversationModel? _selectedConversation;
  List<QAMessageModel> _messages = [];
  List<QAUploadedVideoModel> _uploadedVideos = [];

  bool _loadingConversations = false;
  bool _loadingMessages = false;
  bool _sending = false;
  bool _uploadingVideo = false;
  bool _startingLive = false;
  bool _showHistory = false;
  bool _showVideoRail = true;
  String? _errorMessage;
  int _videoPage = 0;
  Timer? _pollTimer;
  Timer? _liveStatusTimer;
  List<CameraModel> _cameras = const [];
  SurveillanceStatusModel? _liveStatus;
  final Map<String, GlobalKey<_QAVideoPlayerCardState>> _videoPlayerKeys = {};

  // Selected Scope Filter: 'all' or one uploaded videoId.
  String _selectedScope = 'all';

  @override
  void initState() {
    super.initState();
    _loadConversations();
    _loadLiveSource();
    _liveStatusTimer = Timer.periodic(
      const Duration(seconds: 3),
      (_) => _loadLiveSource(),
    );
  }

  @override
  void dispose() {
    _pollTimer?.cancel();
    _liveStatusTimer?.cancel();
    _questionController.dispose();
    _scrollController.dispose();
    super.dispose();
  }

  void _checkAndStartPolling() {
    _pollTimer?.cancel();
    final hasProcessing = _uploadedVideos.any((v) => v.isProcessing);
    if (hasProcessing) {
      _pollTimer = Timer.periodic(
        const Duration(seconds: 3),
        (_) => _pollVideoStatuses(),
      );
    }
  }

  Future<void> _pollVideoStatuses() async {
    if (_selectedConversation == null) return;
    try {
      final videos = await _qaService.listUploadedVideos(
        _selectedConversation!.id,
      );
      if (!mounted) return;
      setState(() {
        _uploadedVideos = videos;
        final lastPage = videos.isEmpty ? 0 : (videos.length - 1) ~/ 4;
        if (_videoPage > lastPage) _videoPage = lastPage;
      });
      if (!videos.any((v) => v.isProcessing)) {
        _pollTimer?.cancel();
      }
    } catch (_) {}
  }

  bool get _hasActiveLiveSource =>
      _liveStatus?.running == true &&
      _liveStatus?.cameraId != null &&
      _liveStatus?.sessionId != null;

  CameraModel? get _liveCamera {
    final cameraId = _liveStatus?.cameraId;
    if (cameraId != null) {
      for (final camera in _cameras) {
        if (camera.id == cameraId) return camera;
      }
    }
    for (final camera in _cameras) {
      if (camera.isActive) return camera;
    }
    return _cameras.isEmpty ? null : _cameras.first;
  }

  String? get _liveSessionSourceId {
    final sessionId = _liveStatus?.sessionId;
    return sessionId == null ? null : 'live_session_$sessionId';
  }

  Future<void> _loadLiveSource() async {
    try {
      final values = await Future.wait([
        _securityService.listCameras(),
        _securityService.surveillanceStatus(),
      ]);
      if (!mounted) return;
      setState(() {
        _cameras = values[0] as List<CameraModel>;
        _liveStatus = values[1] as SurveillanceStatusModel;
        if (_cameras.isNotEmpty &&
            _uploadedVideos.isEmpty &&
            _selectedScope == 'all') {
          _selectedScope = _liveScope;
        }
      });
    } catch (_) {
      // The Q&A page remains usable for uploaded videos if live status is
      // temporarily unavailable.
    }
  }

  Future<void> _loadConversations() async {
    setState(() => _loadingConversations = true);
    try {
      final convs = await _qaService.listConversations();
      setState(() {
        _conversations = convs;
        _loadingConversations = false;
        if (_selectedConversation == null && convs.isNotEmpty) {
          _selectConversation(convs.first);
        }
      });
    } catch (e) {
      setState(() {
        _errorMessage = 'Không thể tải lịch sử hỏi đáp: $e';
        _loadingConversations = false;
      });
    }
  }

  Future<void> _selectConversation(QAConversationModel conv) async {
    setState(() {
      _selectedConversation = conv;
      _loadingMessages = true;
      _errorMessage = null;
    });

    try {
      final detail = await _qaService.getConversationDetail(conv.id);
      setState(() {
        _messages = detail.messages;
        _uploadedVideos = detail.uploadedVideos;
        _videoPage = 0;
        if (_selectedScope != _liveScope &&
            !_uploadedVideos.any((video) => video.videoId == _selectedScope)) {
          _selectedScope = 'all';
        }
        _loadingMessages = false;
      });
      _checkAndStartPolling();
      _scrollToBottom();
    } catch (e) {
      setState(() {
        _errorMessage = 'Không thể tải tin nhắn: $e';
        _loadingMessages = false;
      });
    }
  }

  Future<void> _createNewConversation() async {
    try {
      final newConv = await _qaService.createConversation(
        title:
            'Hỏi đáp mới (${DateTime.now().hour}:${DateTime.now().minute.toString().padLeft(2, '0')})',
      );
      setState(() {
        _conversations.insert(0, newConv);
        _selectedConversation = newConv;
        _messages = [];
        _uploadedVideos = [];
        _selectedScope = 'all';
        _videoPage = 0;
      });
      _pollTimer?.cancel();
    } catch (e) {
      _showSnackBar('Lỗi tạo phiên hỏi đáp: $e');
    }
  }

  Future<void> _deleteConversation(int id) async {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: Text('Xác nhận xóa phiên hỏi đáp'),
        content: Text(
          'Xóa phiên hỏi đáp này sẽ đồng thời xóa toàn bộ tin nhắn, video đã tải lên và dữ liệu AI đã phân tích của phiên.',
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(ctx, false),
            child: Text('Hủy'),
          ),
          FilledButton(
            style: FilledButton.styleFrom(backgroundColor: AppColors.danger),
            onPressed: () => Navigator.pop(ctx, true),
            child: Text('Xóa'),
          ),
        ],
      ),
    );

    if (confirmed != true) return;

    try {
      await _qaService.deleteConversation(id);
      setState(() {
        _conversations.removeWhere((c) => c.id == id);
        if (_selectedConversation?.id == id) {
          _selectedConversation = _conversations.isNotEmpty
              ? _conversations.first
              : null;
          if (_selectedConversation != null) {
            _selectConversation(_selectedConversation!);
          } else {
            _messages = [];
            _uploadedVideos = [];
            _selectedScope = 'all';
          }
        }
      });
      _showSnackBar('Đã xóa phiên hỏi đáp và dữ liệu video liên quan');
    } catch (e) {
      _showSnackBar('Không thể xóa: $e');
    }
  }

  Future<void> _pickAndUploadVideo() async {
    if (_uploadingVideo) return;

    // Nếu chưa có conversation, tạo mới trước
    if (_selectedConversation == null) {
      await _createNewConversation();
      if (_selectedConversation == null) return;
    }

    try {
      final result = await FilePicker.platform.pickFiles(
        type: FileType.custom,
        allowedExtensions: ['mp4', 'avi', 'mov', 'mkv', 'webm'],
        withReadStream: true,
      );

      final file = result?.files.single;
      if (file == null) return;
      if (file.readStream == null && file.bytes == null && file.path == null) {
        setState(() {
          _errorMessage = 'Dữ liệu video đã chọn không khả dụng.';
        });
        return;
      }

      setState(() {
        _uploadingVideo = true;
        _errorMessage = null;
      });

      final uploaded = await _qaService.uploadVideo(
        conversationId: _selectedConversation!.id,
        path: file.path,
        stream: file.readStream,
        length: file.size,
        bytes: file.bytes,
        filename: file.name,
      );

      setState(() {
        _uploadedVideos.insert(0, uploaded);
        _selectedScope = uploaded.videoId;
        _videoPage = 0;
        _showVideoRail = true;
        _uploadingVideo = false;
      });

      _showSnackBar(
        'Đã tải video lên. AI đang bắt đầu xử lý và lập chỉ mục frames...',
      );
      _checkAndStartPolling();
    } catch (e) {
      setState(() {
        _uploadingVideo = false;
        _errorMessage = 'Lỗi tải video lên: $e';
      });
      _showSnackBar('Lỗi tải video lên: $e');
    }
  }

  Future<void> _deleteUploadedVideo(QAUploadedVideoModel video) async {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: Text('Xác nhận xóa video'),
        content: Text(
          'Bạn có chắc muốn xóa video "${video.filename}"?\nToàn bộ dữ liệu khung hình và AI nhận dạng liên quan đến video này sẽ được xóa khỏi cơ sở dữ liệu.',
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(ctx, false),
            child: Text('Hủy'),
          ),
          FilledButton(
            style: FilledButton.styleFrom(backgroundColor: AppColors.danger),
            onPressed: () => Navigator.pop(ctx, true),
            child: Text('Xóa'),
          ),
        ],
      ),
    );

    if (confirmed != true) return;

    try {
      await _qaService.deleteUploadedVideo(video.videoId);
      setState(() {
        _uploadedVideos.removeWhere((v) => v.videoId == video.videoId);
        if (_selectedScope == video.videoId) {
          _selectedScope = 'all';
        }
        final lastPage = _uploadedVideos.isEmpty
            ? 0
            : (_uploadedVideos.length - 1) ~/ 4;
        if (_videoPage > lastPage) _videoPage = lastPage;
      });
      _showSnackBar(
        'Đã xóa video "${video.filename}" và các dữ liệu liên quan',
      );
    } catch (e) {
      _showSnackBar('Lỗi xóa video: $e');
    }
  }

  Future<void> _retryUploadedVideo(QAUploadedVideoModel video) async {
    try {
      final updated = await _qaService.retryVideo(video.videoId);
      setState(() {
        final idx = _uploadedVideos.indexWhere(
          (v) => v.videoId == video.videoId,
        );
        if (idx != -1) {
          _uploadedVideos[idx] = updated;
        }
        _selectedScope = video.videoId;
      });
      _showSnackBar('Đang bắt đầu xử lý lại video "${video.filename}"...');
      _checkAndStartPolling();
    } catch (e) {
      _showSnackBar('Không thể thử lại: $e');
    }
  }

  Future<void> _handleSend([String? presetText]) async {
    final text = presetText ?? _questionController.text.trim();
    if (text.isEmpty || _sending) return;

    if (_selectedScope == _liveScope && !_hasActiveLiveSource) {
      _showSnackBar('Khởi động livestream trước khi đặt câu hỏi.');
      return;
    }

    if (presetText == null) {
      _questionController.clear();
    }

    setState(() {
      _sending = true;
      _errorMessage = null;
    });

    try {
      final responseMessage = await _qaService.askQuestion(
        question: text,
        conversationId: _selectedConversation?.id,
        cameraId: _selectedScope == _liveScope ? _liveStatus?.cameraId : null,
        sessionOrVideoId: _selectedScope == _liveScope
            ? _liveSessionSourceId
            : _selectedScope == 'all'
            ? null
            : _selectedScope,
        sessionOrVideoIds: _selectedScope == 'all'
            ? _uploadedVideos.map((video) => video.videoId).toList()
            : null,
        responseLanguage: context.appSettings.isVietnamese ? 'vi' : 'en',
      );

      setState(() {
        _messages.add(responseMessage);
        _sending = false;
      });
      _scrollToBottom();
      _loadConversations();
    } catch (e) {
      setState(() {
        _errorMessage = 'Lỗi truy vấn AI: $e';
        _sending = false;
      });
    }
  }

  Future<void> _startLiveSource() async {
    final camera = _liveCamera;
    if (camera == null || _startingLive) {
      if (camera == null) {
        _showSnackBar('Thêm camera trong trang Giám sát rồi quay lại đây.');
      }
      return;
    }

    setState(() {
      _startingLive = true;
      _errorMessage = null;
    });
    try {
      final status = await _securityService.startSurveillance(camera.id);
      if (!mounted) return;
      setState(() {
        _liveStatus = status;
        _selectedScope = _liveScope;
        _showVideoRail = true;
      });
      _showSnackBar('Đã bắt đầu livestream ${camera.name}.');
    } catch (e) {
      _showSnackBar('Không thể bắt đầu livestream: $e');
    } finally {
      if (mounted) setState(() => _startingLive = false);
    }
  }

  void _scrollToBottom() {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (_scrollController.hasClients) {
        _scrollController.animateTo(
          _scrollController.position.maxScrollExtent,
          duration: const Duration(milliseconds: 300),
          curve: Curves.easeOut,
        );
      }
    });
  }

  void _showSnackBar(String msg) {
    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(content: Text(msg), duration: const Duration(seconds: 3)),
    );
  }

  @override
  Widget build(BuildContext context) {
    final mediaQuery = MediaQuery.of(context);
    final viewportWidth = mediaQuery.size.width;
    final isDesktop = viewportWidth >= AppBreakpoints.compact;
    final historySidebarWidth = (viewportWidth * 0.22)
        .clamp(280.0, 340.0)
        .toDouble();

    // This screen is information-dense, but it should still use the same
    // comfortable reading scale as the rest of the desktop application.
    final inheritedTextScale = mediaQuery.textScaler.scale(16) / 16;

    return MediaQuery(
      data: mediaQuery.copyWith(
        textScaler: TextScaler.linear(inheritedTextScale * _textScaleBoost),
      ),
      child: Scaffold(
        backgroundColor: AppColors.background,
        body: Row(
          children: [
            // Sidebar lịch sử (nếu là màn hình lớn)
            if (isDesktop && _showHistory)
              Container(
                key: const ValueKey('conversation-history-sidebar'),
                width: historySidebarWidth,
                decoration: BoxDecoration(
                  color: AppColors.surface,
                  border: Border(right: BorderSide(color: AppColors.border)),
                ),
                child: _buildConversationSidebar(),
              ),

            // Main Chat Area
            Expanded(
              child: Column(
                children: [
                  _buildHeader(isDesktop),
                  _buildScopeAndPromptsBar(),
                  Divider(height: 1, color: AppColors.border),
                  Expanded(
                    child:
                        MediaQuery.sizeOf(context).width >=
                            AppBreakpoints.desktop
                        ? _buildWideChatWorkspace()
                        : Column(
                            children: [
                              _buildVideoWorkspace(),
                              Divider(height: 1, color: AppColors.border),
                              Expanded(child: _buildChatBody()),
                              _buildInputBar(),
                            ],
                          ),
                  ),
                ],
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildHeader(bool isDesktop) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 24, vertical: 18),
      decoration: BoxDecoration(
        color: AppColors.surface,
        border: Border(bottom: BorderSide(color: AppColors.border)),
      ),
      child: Row(
        children: [
          if (isDesktop) ...[
            IconButton(
              onPressed: () => setState(() => _showHistory = !_showHistory),
              icon: Icon(
                _showHistory ? Icons.menu_open_rounded : Icons.history_rounded,
              ),
              color: AppColors.textMuted,
              tooltip: context.tr('Lịch sử hỏi đáp'),
            ),
            const SizedBox(width: 4),
          ],
          Container(
            padding: const EdgeInsets.all(10),
            decoration: BoxDecoration(
              color: AppColors.tealSoft,
              borderRadius: BorderRadius.circular(AppRadii.sm),
            ),
            child: Icon(Icons.psychology, color: AppColors.teal, size: 28),
          ),
          const SizedBox(width: 12),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  'Hỏi đáp video giám sát',
                  style: TextStyle(
                    fontSize: 22,
                    fontWeight: FontWeight.w800,
                    color: AppColors.text,
                  ),
                ),
                Text(
                  'Chọn video, đặt câu hỏi và kiểm tra bằng chứng theo thời gian',
                  style: TextStyle(fontSize: 14, color: AppColors.textMuted),
                ),
              ],
            ),
          ),
          ElevatedButton.icon(
            onPressed: _createNewConversation,
            icon: Icon(Icons.add, size: 20),
            label: Text('Phiên mới'),
            style: ElevatedButton.styleFrom(
              backgroundColor: AppColors.teal,
              foregroundColor: Colors.white,
              minimumSize: const Size(48, 48),
              padding: const EdgeInsets.symmetric(horizontal: 18, vertical: 12),
              shape: RoundedRectangleBorder(
                borderRadius: BorderRadius.circular(AppRadii.sm),
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildScopeAndPromptsBar() {
    return Container(
      padding: const EdgeInsets.fromLTRB(24, 14, 24, 12),
      color: AppColors.surface,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          if (_errorMessage != null)
            Container(
              margin: const EdgeInsets.only(bottom: 8),
              padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 8),
              decoration: BoxDecoration(
                color: AppColors.danger.withAlpha(20),
                borderRadius: BorderRadius.circular(AppRadii.sm),
                border: Border.all(color: AppColors.danger.withAlpha(50)),
              ),
              child: Row(
                children: [
                  Icon(Icons.error_outline, size: 18, color: AppColors.danger),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Text(
                      _errorMessage!,
                      style: TextStyle(fontSize: 12, color: AppColors.danger),
                    ),
                  ),
                  IconButton(
                    icon: Icon(Icons.close, size: 16, color: AppColors.danger),
                    onPressed: () => setState(() => _errorMessage = null),
                  ),
                ],
              ),
            ),

          Row(
            children: [
              OutlinedButton.icon(
                onPressed: _uploadingVideo ? null : _pickAndUploadVideo,
                icon: _uploadingVideo
                    ? const SizedBox(
                        width: 14,
                        height: 14,
                        child: CircularProgressIndicator(strokeWidth: 2),
                      )
                    : const Icon(Icons.add_rounded, size: 17),
                label: Text(_uploadingVideo ? 'Đang tải...' : 'Thêm video'),
                style: OutlinedButton.styleFrom(
                  foregroundColor: AppColors.teal,
                  side: BorderSide(color: AppColors.borderStrong),
                  minimumSize: const Size(48, 48),
                  padding: const EdgeInsets.symmetric(horizontal: 16),
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(AppRadii.sm),
                  ),
                ),
              ),
              const SizedBox(width: 10),
              Expanded(
                child: PopupMenuButton<String>(
                  enabled: true,
                  onSelected: (value) => setState(() {
                    _selectedScope = value;
                    if (value == 'all') _videoPage = 0;
                    if (value != 'all') _showVideoRail = true;
                  }),
                  itemBuilder: (context) => [
                    PopupMenuItem(
                      key: const ValueKey('qa-live-scope-option'),
                      value: _liveScope,
                      child: Row(
                        children: [
                          Icon(
                            _hasActiveLiveSource
                                ? Icons.videocam
                                : Icons.videocam_off_outlined,
                            size: 17,
                            color: _hasActiveLiveSource
                                ? AppColors.danger
                                : AppColors.textMuted,
                          ),
                          const SizedBox(width: 10),
                          Expanded(
                            child: Text(
                              _hasActiveLiveSource
                                  ? 'Trực tiếp: ${_liveCamera?.name ?? 'Camera'}'
                                  : _liveCamera == null
                                  ? 'Livestream: Chưa cấu hình camera'
                                  : 'Trực tiếp (đang dừng): ${_liveCamera!.name}',
                              overflow: TextOverflow.ellipsis,
                            ),
                          ),
                        ],
                      ),
                    ),
                    if (_uploadedVideos.isNotEmpty) const PopupMenuDivider(),
                    if (_uploadedVideos.isNotEmpty)
                      PopupMenuItem(
                        value: 'all',
                        child: Row(
                          children: [
                            const Icon(Icons.grid_view_rounded, size: 17),
                            const SizedBox(width: 10),
                            Text('Tất cả video (${_uploadedVideos.length})'),
                          ],
                        ),
                      ),
                    if (_uploadedVideos.isNotEmpty) const PopupMenuDivider(),
                    for (final video in _uploadedVideos)
                      PopupMenuItem(
                        value: video.videoId,
                        child: Row(
                          children: [
                            Icon(
                              video.isCompleted
                                  ? Icons.check_circle
                                  : video.isFailed
                                  ? Icons.error
                                  : Icons.pending,
                              size: 16,
                              color: video.isCompleted
                                  ? AppColors.success
                                  : video.isFailed
                                  ? AppColors.danger
                                  : AppColors.warning,
                            ),
                            const SizedBox(width: 10),
                            Expanded(
                              child: Text(
                                _videoDisplayName(video),
                                overflow: TextOverflow.ellipsis,
                              ),
                            ),
                          ],
                        ),
                      ),
                  ],
                  child: Container(
                    height: 48,
                    padding: const EdgeInsets.symmetric(horizontal: 16),
                    decoration: BoxDecoration(
                      color: AppColors.surfaceSubtle,
                      borderRadius: BorderRadius.circular(AppRadii.sm),
                      border: Border.all(color: AppColors.border),
                    ),
                    child: Row(
                      children: [
                        Icon(
                          _selectedScope == _liveScope
                              ? Icons.videocam_outlined
                              : _selectedScope == 'all'
                              ? Icons.grid_view_rounded
                              : Icons.play_circle_outline,
                          size: 17,
                          color: _selectedScope == _liveScope
                              ? AppColors.danger
                              : AppColors.teal,
                        ),
                        const SizedBox(width: 8),
                        Expanded(
                          child: Text(
                            _scopeLabel(),
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            style: const TextStyle(
                              fontSize: 14,
                              fontWeight: FontWeight.w600,
                            ),
                          ),
                        ),
                        const Icon(Icons.expand_more, size: 18),
                      ],
                    ),
                  ),
                ),
              ),
              const SizedBox(width: 6),
              IconButton(
                onPressed: _uploadedVideos.isEmpty ? null : _showVideoLibrary,
                icon: const Icon(Icons.video_library_outlined, size: 20),
                tooltip: context.tr('Quản lý video'),
              ),
            ],
          ),
        ],
      ),
    );
  }

  String _scopeLabel() {
    if (_selectedScope == _liveScope) {
      if (_hasActiveLiveSource) {
        return 'Hỏi trên livestream: ${_liveCamera?.name ?? 'Camera'}';
      }
      return _liveCamera == null
          ? 'Livestream: Chưa cấu hình camera'
          : 'Livestream đang dừng: ${_liveCamera!.name}';
    }
    if (_uploadedVideos.isEmpty) {
      return 'Chưa có video';
    }
    if (_selectedScope == 'all') {
      return 'Hỏi trên tất cả ${_uploadedVideos.length} video';
    }
    final video = _videoForId(_selectedScope);
    return video == null ? 'Chọn video' : _videoDisplayName(video);
  }

  String _videoDisplayName(QAUploadedVideoModel video) {
    final duplicates = _uploadedVideos
        .where((item) => item.filename == video.filename)
        .toList();
    if (duplicates.length <= 1) return video.filename;
    final position = duplicates.indexWhere(
      (item) => item.videoId == video.videoId,
    );
    return '${video.filename} (${position + 1})';
  }

  Future<void> _showVideoLibrary() async {
    await showDialog<void>(
      context: context,
      builder: (dialogContext) => AlertDialog(
        title: Row(
          children: [
            const Icon(Icons.video_library_outlined, size: 22),
            const SizedBox(width: 10),
            Text('Thư viện video (${_uploadedVideos.length})'),
          ],
        ),
        content: SizedBox(
          width: 520,
          child: ListView.separated(
            shrinkWrap: true,
            itemCount: _uploadedVideos.length,
            separatorBuilder: (_, _) => Divider(color: AppColors.border),
            itemBuilder: (context, index) {
              final video = _uploadedVideos[index];
              return ListTile(
                contentPadding: EdgeInsets.zero,
                leading: Icon(
                  video.isCompleted
                      ? Icons.check_circle
                      : video.isFailed
                      ? Icons.error
                      : Icons.pending,
                  color: video.isCompleted
                      ? AppColors.success
                      : video.isFailed
                      ? AppColors.danger
                      : AppColors.warning,
                ),
                title: Text(
                  _videoDisplayName(video),
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                ),
                subtitle: Text(
                  video.isCompleted
                      ? '${video.indexedFrames} khung hình đã phân tích'
                      : video.isFailed
                      ? 'Xử lý thất bại'
                      : 'Đang xử lý ${video.processedFrames}/${video.totalFrames}',
                  style: TextStyle(fontSize: 11, color: AppColors.textMuted),
                ),
                trailing: Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    if (video.isFailed)
                      IconButton(
                        icon: const Icon(Icons.refresh, size: 19),
                        tooltip: context.tr('Thử lại'),
                        onPressed: () {
                          Navigator.pop(dialogContext);
                          _retryUploadedVideo(video);
                        },
                      ),
                    IconButton(
                      icon: Icon(
                        Icons.delete_outline,
                        size: 19,
                        color: AppColors.danger,
                      ),
                      tooltip: context.tr('Xóa video'),
                      onPressed: () {
                        Navigator.pop(dialogContext);
                        _deleteUploadedVideo(video);
                      },
                    ),
                  ],
                ),
                onTap: () {
                  Navigator.pop(dialogContext);
                  setState(() => _selectedScope = video.videoId);
                },
              );
            },
          ),
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(dialogContext),
            child: Text('Đóng'),
          ),
        ],
      ),
    );
  }

  GlobalKey<_QAVideoPlayerCardState> _videoKey(String videoId) {
    return _videoPlayerKeys.putIfAbsent(
      videoId,
      () => GlobalKey<_QAVideoPlayerCardState>(),
    );
  }

  QAUploadedVideoModel? _videoForId(String? videoId) {
    if (videoId == null) return null;
    for (final video in _uploadedVideos) {
      if (video.videoId == videoId) return video;
    }
    return null;
  }

  void _focusEvidence(QAEvidenceModel evidence) {
    final sourceId =
        evidence.sourceVideoId ??
        (_selectedScope == 'all' ? null : _selectedScope);
    if (sourceId?.startsWith('live_session_') == true) {
      setState(() {
        _selectedScope = _liveScope;
        _showVideoRail = true;
      });
      return;
    }
    final source = _videoForId(sourceId);
    if (source == null) {
      _showSnackBar('Không xác định được video nguồn của bằng chứng này.');
      return;
    }
    setState(() {
      _selectedScope = source.videoId;
      _showVideoRail = true;
    });
    WidgetsBinding.instance.addPostFrameCallback((_) {
      final railState = _videoKey('rail_${source.videoId}').currentState;
      final gridState = _videoKey('grid_${source.videoId}').currentState;
      final fallbackState = _videoKey(source.videoId).currentState;
      (railState ?? gridState ?? fallbackState)?.seekTo(
        Duration(milliseconds: (evidence.startTimestamp * 1000).round()),
      );
    });
  }

  Widget _buildLivePreview({double? height}) {
    final cameraName = _liveCamera?.name ?? 'Camera';
    final cacheKey = DateTime.now().millisecondsSinceEpoch;
    return Container(
      key: const ValueKey('qa-live-preview'),
      height: height,
      color: Colors.black,
      child: Stack(
        fit: StackFit.expand,
        children: [
          Image.network(
            '${ApiConfig.baseUrl}/surveillance/frame?t=$cacheKey',
            fit: BoxFit.contain,
            gaplessPlayback: true,
            errorBuilder: (context, error, stackTrace) => Center(
              child: Icon(
                Icons.videocam_off_outlined,
                size: 42,
                color: Colors.white.withAlpha(150),
              ),
            ),
          ),
          Positioned(
            left: 12,
            top: 12,
            child: Container(
              padding: const EdgeInsets.symmetric(horizontal: 9, vertical: 5),
              decoration: BoxDecoration(
                color: AppColors.danger,
                borderRadius: BorderRadius.circular(999),
              ),
              child: Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  const Icon(Icons.circle, size: 8, color: Colors.white),
                  const SizedBox(width: 6),
                  Text(
                    'LIVE • $cameraName',
                    style: const TextStyle(
                      color: Colors.white,
                      fontSize: 11,
                      fontWeight: FontWeight.w800,
                    ),
                  ),
                ],
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildInactiveLivePanel({double? height}) {
    final camera = _liveCamera;
    return Container(
      key: const ValueKey('qa-live-stopped-panel'),
      height: height,
      width: double.infinity,
      color: AppColors.surfaceSubtle,
      padding: const EdgeInsets.all(12),
      child: Center(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(
              Icons.videocam_off_outlined,
              color: AppColors.textSubtle,
              size: 30,
            ),
            const SizedBox(height: 5),
            Text(
              camera == null
                  ? 'Chưa cấu hình camera trực tiếp'
                  : 'Livestream đang dừng',
              textAlign: TextAlign.center,
              style: TextStyle(
                color: AppColors.text,
                fontWeight: FontWeight.w700,
              ),
            ),
            const SizedBox(height: 3),
            Text(
              camera == null
                  ? 'Thêm camera trong trang Giám sát rồi quay lại đây.'
                  : 'Bắt đầu livestream để đặt câu hỏi về hình ảnh trực tiếp.',
              maxLines: 2,
              overflow: TextOverflow.ellipsis,
              textAlign: TextAlign.center,
              style: TextStyle(color: AppColors.textMuted, fontSize: 12),
            ),
            const SizedBox(height: 7),
            if (camera != null)
              ElevatedButton.icon(
                key: const ValueKey('qa-start-livestream'),
                onPressed: _startingLive ? null : _startLiveSource,
                icon: _startingLive
                    ? const SizedBox(
                        width: 15,
                        height: 15,
                        child: CircularProgressIndicator(strokeWidth: 2),
                      )
                    : const Icon(Icons.play_arrow_rounded, size: 18),
                label: Text(
                  _startingLive ? 'Đang khởi động...' : 'Bắt đầu livestream',
                ),
              )
            else
              OutlinedButton.icon(
                onPressed: _loadLiveSource,
                icon: const Icon(Icons.refresh_rounded, size: 17),
                label: Text('Làm mới trạng thái'),
              ),
          ],
        ),
      ),
    );
  }

  Widget _buildVideoWorkspace() {
    if (_selectedScope == _liveScope) {
      return _hasActiveLiveSource
          ? _buildLivePreview(height: 160)
          : _buildInactiveLivePanel(height: 160);
    }
    if (_uploadedVideos.isEmpty) {
      return Container(
        height: 138,
        width: double.infinity,
        color: AppColors.surfaceSubtle,
        child: Center(
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Icon(
                Icons.video_library_outlined,
                color: AppColors.textSubtle,
                size: 34,
              ),
              const SizedBox(height: 8),
              Text(
                'Tải video lên để xem và đặt câu hỏi',
                style: TextStyle(
                  color: AppColors.text,
                  fontWeight: FontWeight.w600,
                ),
              ),
              const SizedBox(height: 8),
              OutlinedButton.icon(
                onPressed: _uploadingVideo ? null : _pickAndUploadVideo,
                icon: Icon(Icons.upload_file, size: 16),
                label: Text('Chọn video'),
                style: OutlinedButton.styleFrom(
                  foregroundColor: AppColors.teal,
                ),
              ),
            ],
          ),
        ),
      );
    }

    final selectedVideo = _videoForId(_selectedScope);
    final allMode = _selectedScope == 'all' || selectedVideo == null;
    final pageCount = (_uploadedVideos.length / 4).ceil();
    final currentPage = pageCount == 0
        ? 0
        : (_videoPage >= pageCount ? pageCount - 1 : _videoPage);
    final visibleVideos = allMode
        ? _uploadedVideos.skip(currentPage * 4).take(4).toList()
        : <QAUploadedVideoModel>[selectedVideo];

    return LayoutBuilder(
      builder: (context, constraints) {
        final useTwoColumns =
            allMode && visibleVideos.length > 1 && constraints.maxWidth >= 720;
        final useCarousel =
            allMode && visibleVideos.length > 1 && constraints.maxWidth < 720;
        final columns = useTwoColumns ? 2 : 1;
        final rows = (visibleVideos.length / columns).ceil();
        final tileHeight = useTwoColumns ? 190.0 : 290.0;
        final contentHeight = useCarousel
            ? 240.0
            : rows * tileHeight + (rows - 1) * 8;

        Widget playerCard(QAUploadedVideoModel video) {
          return _QAVideoPlayerCard(
            key: _videoKey('grid_${video.videoId}'),
            video: video,
            displayName: _videoDisplayName(video),
            contentUrl: _qaService.videoContentUrl(video.videoId),
            isQueryTarget: !allMode,
            onSelectForQuery: () {
              setState(() => _selectedScope = video.videoId);
            },
          );
        }

        return Container(
          color: AppColors.surfaceSubtle,
          padding: const EdgeInsets.fromLTRB(18, 10, 18, 14),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Row(
                children: [
                  Icon(
                    allMode
                        ? Icons.grid_view_rounded
                        : Icons.play_circle_outline,
                    color: AppColors.teal,
                    size: 18,
                  ),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Text(
                      allMode
                          ? '${_uploadedVideos.length} video trong phạm vi truy vấn'
                          : 'Video đang được chọn',
                      style: TextStyle(
                        color: AppColors.text,
                        fontSize: 13,
                        fontWeight: FontWeight.w700,
                      ),
                    ),
                  ),
                  if (allMode && pageCount > 1) ...[
                    IconButton(
                      visualDensity: VisualDensity.compact,
                      onPressed: currentPage == 0
                          ? null
                          : () => setState(() => _videoPage = currentPage - 1),
                      icon: const Icon(Icons.chevron_left, size: 20),
                    ),
                    Text(
                      '${currentPage * 4 + 1}–${currentPage * 4 + visibleVideos.length} / ${_uploadedVideos.length}',
                      style: TextStyle(
                        color: AppColors.textMuted,
                        fontSize: 11,
                        fontWeight: FontWeight.w600,
                      ),
                    ),
                    IconButton(
                      visualDensity: VisualDensity.compact,
                      onPressed: currentPage >= pageCount - 1
                          ? null
                          : () => setState(() => _videoPage = currentPage + 1),
                      icon: const Icon(Icons.chevron_right, size: 20),
                    ),
                  ],
                ],
              ),
              const SizedBox(height: 8),
              SizedBox(
                height: contentHeight,
                child: useCarousel
                    ? ListView.separated(
                        scrollDirection: Axis.horizontal,
                        itemCount: visibleVideos.length,
                        separatorBuilder: (_, _) => const SizedBox(width: 8),
                        itemBuilder: (context, index) => SizedBox(
                          width: constraints.maxWidth * 0.82,
                          child: playerCard(visibleVideos[index]),
                        ),
                      )
                    : GridView.builder(
                        physics: const NeverScrollableScrollPhysics(),
                        itemCount: visibleVideos.length,
                        gridDelegate: SliverGridDelegateWithFixedCrossAxisCount(
                          crossAxisCount: columns,
                          mainAxisExtent: tileHeight,
                          crossAxisSpacing: 8,
                          mainAxisSpacing: 8,
                        ),
                        itemBuilder: (context, index) =>
                            playerCard(visibleVideos[index]),
                      ),
              ),
            ],
          ),
        );
      },
    );
  }

  Widget _buildWideChatWorkspace() {
    return Row(
      children: [
        Expanded(
          child: Column(
            children: [
              Expanded(child: _buildChatBody()),
              _buildInputBar(),
            ],
          ),
        ),
        _buildVideoRail(),
      ],
    );
  }

  Widget _buildVideoRail() {
    const expandedWidth = 400.0;
    const collapsedWidth = 60.0;
    final selectedVideo = _videoForId(_selectedScope);
    final videos = <QAUploadedVideoModel>[
      ?selectedVideo,
      ..._uploadedVideos.where(
        (video) => video.videoId != selectedVideo?.videoId,
      ),
    ];

    return AnimatedSize(
      duration: const Duration(milliseconds: 240),
      curve: Curves.easeInOutCubic,
      alignment: Alignment.centerRight,
      clipBehavior: Clip.hardEdge,
      child: SizedBox(
        key: const ValueKey('video-rail'),
        width: _showVideoRail ? expandedWidth : collapsedWidth,
        child: _showVideoRail
            ? DecoratedBox(
                decoration: BoxDecoration(
                  color: AppColors.surfaceSubtle,
                  border: Border(left: BorderSide(color: AppColors.border)),
                ),
                child: Column(
                  children: [
                    Container(
                      height: 60,
                      padding: const EdgeInsets.only(left: 18, right: 6),
                      decoration: BoxDecoration(
                        color: AppColors.surface,
                        border: Border(
                          bottom: BorderSide(color: AppColors.border),
                        ),
                      ),
                      child: Row(
                        children: [
                          Icon(
                            Icons.video_library_outlined,
                            color: AppColors.teal,
                            size: 24,
                          ),
                          const SizedBox(width: 8),
                          Expanded(
                            child: Text(
                              _selectedScope == _liveScope
                                  ? 'Livestream'
                                  : 'Video (${_uploadedVideos.length})',
                              style: TextStyle(
                                color: AppColors.text,
                                fontSize: 15,
                                fontWeight: FontWeight.w800,
                              ),
                            ),
                          ),
                          IconButton(
                            key: const ValueKey('collapse-video-rail'),
                            onPressed: () =>
                                setState(() => _showVideoRail = false),
                            tooltip: context.tr('Collapse video panel'),
                            icon: const Icon(Icons.keyboard_double_arrow_right),
                          ),
                        ],
                      ),
                    ),
                    Expanded(
                      child: _selectedScope == _liveScope
                          ? Padding(
                              padding: const EdgeInsets.all(10),
                              child: _hasActiveLiveSource
                                  ? _buildLivePreview()
                                  : _buildInactiveLivePanel(),
                            )
                          : videos.isEmpty
                          ? _buildEmptyVideoRail()
                          : ListView.separated(
                              padding: const EdgeInsets.all(10),
                              itemCount: videos.length,
                              separatorBuilder: (_, _) =>
                                  const SizedBox(height: 10),
                              itemBuilder: (context, index) {
                                final video = videos[index];
                                return SizedBox(
                                  height: 200,
                                  child: _QAVideoPlayerCard(
                                    key: _videoKey('rail_${video.videoId}'),
                                    video: video,
                                    displayName: _videoDisplayName(video),
                                    contentUrl: _qaService.videoContentUrl(
                                      video.videoId,
                                    ),
                                    isQueryTarget:
                                        _selectedScope == video.videoId,
                                    onSelectForQuery: () => setState(
                                      () => _selectedScope = video.videoId,
                                    ),
                                  ),
                                );
                              },
                            ),
                    ),
                  ],
                ),
              )
            : DecoratedBox(
                decoration: BoxDecoration(
                  color: AppColors.surface,
                  border: Border(left: BorderSide(color: AppColors.border)),
                ),
                child: Align(
                  alignment: Alignment.topCenter,
                  child: Padding(
                    padding: const EdgeInsets.only(top: 8),
                    child: IconButton(
                      key: const ValueKey('expand-video-rail'),
                      onPressed: () => setState(() => _showVideoRail = true),
                      tooltip: context.tr('Expand video panel'),
                      color: AppColors.tealDark,
                      icon: const Icon(Icons.keyboard_double_arrow_left),
                    ),
                  ),
                ),
              ),
      ),
    );
  }

  Widget _buildEmptyVideoRail() {
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(24),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(
              Icons.video_library_outlined,
              color: AppColors.textSubtle,
              size: 44,
            ),
            const SizedBox(height: 10),
            Text(
              'Chưa có video',
              style: TextStyle(
                color: AppColors.text,
                fontSize: 16,
                fontWeight: FontWeight.w700,
              ),
            ),
            const SizedBox(height: 10),
            OutlinedButton.icon(
              onPressed: _uploadingVideo ? null : _pickAndUploadVideo,
              icon: const Icon(Icons.add_rounded, size: 17),
              label: Text(_uploadingVideo ? 'Đang tải...' : 'Thêm video'),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildConversationSidebar() {
    if (_loadingConversations) {
      return Center(child: CircularProgressIndicator());
    }

    return Column(
      children: [
        Padding(
          padding: const EdgeInsets.all(12),
          child: Row(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            children: [
              Expanded(
                child: Text(
                  'Lịch sử phiên hỏi đáp',
                  maxLines: 2,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(fontSize: 14, fontWeight: FontWeight.w700),
                ),
              ),
              IconButton(
                icon: Icon(Icons.refresh, size: 18),
                onPressed: _loadConversations,
                tooltip: context.tr('Làm mới'),
              ),
            ],
          ),
        ),
        Divider(height: 1, color: AppColors.border),
        Expanded(
          child: _conversations.isEmpty
              ? Center(
                  child: Text(
                    'Chưa có phiên hỏi đáp nào',
                    style: TextStyle(color: AppColors.textMuted, fontSize: 12),
                  ),
                )
              : ListView.builder(
                  itemCount: _conversations.length,
                  itemBuilder: (context, index) {
                    final conv = _conversations[index];
                    final isSelected = conv.id == _selectedConversation?.id;
                    final createdDate = formatBackendTimestamp(
                      conv.createdAt,
                      style: TimestampDisplayStyle.dayMonthYear,
                      fallback: context.tr('Unknown date'),
                    );
                    return Container(
                      color: isSelected
                          ? AppColors.tealSoft
                          : Colors.transparent,
                      child: ListTile(
                        dense: true,
                        contentPadding: const EdgeInsets.only(
                          left: 16,
                          right: 8,
                        ),
                        minLeadingWidth: 24,
                        horizontalTitleGap: 10,
                        minVerticalPadding: 10,
                        leading: Icon(
                          Icons.chat_bubble_outline,
                          size: 18,
                          color: isSelected
                              ? AppColors.teal
                              : AppColors.textMuted,
                        ),
                        title: Text(
                          conv.title,
                          maxLines: 2,
                          overflow: TextOverflow.ellipsis,
                          style: TextStyle(
                            fontSize: 13,
                            fontWeight: isSelected
                                ? FontWeight.w600
                                : FontWeight.normal,
                            color: isSelected
                                ? AppColors.tealDark
                                : AppColors.text,
                          ),
                        ),
                        subtitle: Padding(
                          padding: const EdgeInsets.only(top: 4),
                          child: Wrap(
                            spacing: 6,
                            runSpacing: 2,
                            crossAxisAlignment: WrapCrossAlignment.center,
                            children: [
                              Icon(
                                Icons.calendar_today_outlined,
                                size: 12,
                                color: AppColors.textSubtle,
                              ),
                              Text(
                                createdDate,
                                style: TextStyle(
                                  fontSize: 11,
                                  color: AppColors.textSubtle,
                                ),
                              ),
                              Text(
                                '• ${conv.messageCount} tin nhắn',
                                style: TextStyle(
                                  fontSize: 11,
                                  color: AppColors.textSubtle,
                                ),
                              ),
                            ],
                          ),
                        ),
                        trailing: IconButton(
                          constraints: const BoxConstraints.tightFor(
                            width: 36,
                            height: 36,
                          ),
                          padding: EdgeInsets.zero,
                          icon: Icon(
                            Icons.delete_outline,
                            size: 16,
                            color: AppColors.textSubtle,
                          ),
                          onPressed: () => _deleteConversation(conv.id),
                          tooltip: context.tr('Xóa phiên này'),
                        ),
                        onTap: () => _selectConversation(conv),
                      ),
                    );
                  },
                ),
        ),
      ],
    );
  }

  Widget _buildChatBody() {
    if (_loadingMessages) {
      return Center(child: CircularProgressIndicator());
    }

    if (_messages.isEmpty) {
      return Center(
        child: Column(
          mainAxisAlignment: MainAxisAlignment.center,
          children: [
            Icon(
              Icons.video_library_outlined,
              size: 64,
              color: AppColors.teal.withAlpha(90),
            ),
            const SizedBox(height: 16),
            Text(
              'Bắt đầu đặt câu hỏi về dữ liệu camera giám sát',
              style: TextStyle(
                fontSize: 19,
                fontWeight: FontWeight.w600,
                color: AppColors.text,
              ),
            ),
            const SizedBox(height: 8),
            Text(
              'Ví dụ: "Có ai lấy balo không?", "Có người nào cầm dao không?", "Ai mặc áo đỏ?"',
              style: TextStyle(fontSize: 14, color: AppColors.textMuted),
            ),
          ],
        ),
      );
    }

    return ListView.builder(
      controller: _scrollController,
      padding: const EdgeInsets.all(16),
      itemCount: _messages.length,
      itemBuilder: (context, index) {
        final msg = _messages[index];
        return _buildMessageItem(msg);
      },
    );
  }

  Widget _buildMessageItem(QAMessageModel msg) {
    return Padding(
      padding: const EdgeInsets.only(bottom: 20),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          // User Question Bubble (Right aligned)
          Align(
            alignment: Alignment.centerRight,
            child: Container(
              constraints: const BoxConstraints(maxWidth: 600),
              padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
              decoration: BoxDecoration(
                color: AppColors.teal,
                borderRadius: BorderRadius.circular(
                  AppRadii.md,
                ).copyWith(bottomRight: Radius.zero),
              ),
              child: Text(
                msg.userQueryVi,
                style: TextStyle(color: Colors.white, fontSize: 14),
              ),
            ),
          ),
          const SizedBox(height: 10),

          // AI Response Card (Left aligned)
          Align(
            alignment: Alignment.centerLeft,
            child: Container(
              constraints: const BoxConstraints(maxWidth: 780),
              padding: const EdgeInsets.all(16),
              decoration: BoxDecoration(
                color: AppColors.surface,
                borderRadius: BorderRadius.circular(AppRadii.md),
                border: Border.all(color: AppColors.border),
                boxShadow: [
                  BoxShadow(
                    color: Colors.black.withAlpha(10),
                    blurRadius: 6,
                    offset: const Offset(0, 2),
                  ),
                ],
              ),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  // Type & Category Badge
                  Row(
                    children: [
                      Container(
                        padding: const EdgeInsets.symmetric(
                          horizontal: 8,
                          vertical: 3,
                        ),
                        decoration: BoxDecoration(
                          color: _getTypeColor(msg.questionType).withAlpha(35),
                          borderRadius: BorderRadius.circular(AppRadii.sm),
                        ),
                        child: Text(
                          _getTypeName(msg.questionType),
                          style: TextStyle(
                            fontSize: 11,
                            fontWeight: FontWeight.w700,
                            color: _getTypeColor(msg.questionType),
                          ),
                        ),
                      ),
                      const Spacer(),
                      Text(
                        msg.createdAt,
                        style: TextStyle(
                          fontSize: 11,
                          color: AppColors.textSubtle,
                        ),
                      ),
                    ],
                  ),
                  const SizedBox(height: 10),

                  _buildResponseContent(msg),

                  // Translation & Reasoning Accordion
                  if (msg.reasoningEn != null &&
                      msg.reasoningEn!.isNotEmpty) ...[
                    const SizedBox(height: 10),
                    Theme(
                      data: Theme.of(
                        context,
                      ).copyWith(dividerColor: Colors.transparent),
                      child: ExpansionTile(
                        tilePadding: EdgeInsets.zero,
                        title: Row(
                          children: [
                            Icon(
                              Icons.translate,
                              size: 14,
                              color: AppColors.teal,
                            ),
                            SizedBox(width: 6),
                            Text(
                              'Chi tiết kỹ thuật',
                              style: TextStyle(
                                fontSize: 12,
                                fontWeight: FontWeight.w600,
                                color: AppColors.teal,
                              ),
                            ),
                          ],
                        ),
                        children: [
                          Container(
                            padding: const EdgeInsets.all(10),
                            decoration: BoxDecoration(
                              color: AppColors.surfaceSubtle,
                              borderRadius: BorderRadius.circular(AppRadii.sm),
                              border: Border.all(color: AppColors.border),
                            ),
                            child: Column(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                Text(
                                  'Query EN: "${msg.translatedQueryEn}"',
                                  style: TextStyle(
                                    fontSize: 12,
                                    fontStyle: FontStyle.italic,
                                  ),
                                ),
                                const SizedBox(height: 4),
                                Text(
                                  'Reasoning: ${msg.reasoningEn}',
                                  style: TextStyle(
                                    fontSize: 12,
                                    color: AppColors.textMuted,
                                  ),
                                ),
                              ],
                            ),
                          ),
                        ],
                      ),
                    ),
                  ],

                  // Evidences section (Timestamps & Snapshots)
                  if (msg.evidences.isNotEmpty) ...[
                    const SizedBox(height: 12),
                    Text(
                      'Bằng chứng theo thời gian',
                      style: TextStyle(
                        fontSize: 12,
                        fontWeight: FontWeight.w700,
                        color: AppColors.textMuted,
                      ),
                    ),
                    const SizedBox(height: 8),
                    Wrap(
                      spacing: 12,
                      runSpacing: 12,
                      children: msg.evidences
                          .map((ev) => _buildEvidenceCard(ev))
                          .toList(),
                    ),
                  ],
                ],
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildResponseContent(QAMessageModel message) {
    final results = _parsePerVideoResults(message.responseVi);
    if (results.isEmpty) {
      return Text(
        message.responseVi,
        style: TextStyle(
          fontSize: 15,
          fontWeight: FontWeight.w600,
          color: AppColors.text,
          height: 1.4,
        ),
      );
    }

    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(
          'Kết quả trên ${results.length} video',
          style: TextStyle(
            fontSize: 14,
            fontWeight: FontWeight.w700,
            color: AppColors.text,
          ),
        ),
        const SizedBox(height: 10),
        LayoutBuilder(
          builder: (context, constraints) {
            final cardWidth = constraints.maxWidth >= 620
                ? (constraints.maxWidth - 10) / 2
                : constraints.maxWidth;
            return Wrap(
              spacing: 10,
              runSpacing: 10,
              children: results.map((result) {
                final negative = _looksLikeNegativeResult(result.value);
                final statusColor = negative
                    ? AppColors.textMuted
                    : AppColors.success;
                return Container(
                  width: cardWidth,
                  padding: const EdgeInsets.all(12),
                  decoration: BoxDecoration(
                    color: AppColors.surfaceSubtle,
                    borderRadius: BorderRadius.circular(AppRadii.sm),
                    border: Border.all(color: AppColors.border),
                  ),
                  child: Row(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Container(
                        width: 28,
                        height: 28,
                        decoration: BoxDecoration(
                          color: statusColor.withAlpha(24),
                          shape: BoxShape.circle,
                        ),
                        child: Icon(
                          negative ? Icons.remove_rounded : Icons.check_rounded,
                          size: 17,
                          color: statusColor,
                        ),
                      ),
                      const SizedBox(width: 10),
                      Expanded(
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Text(
                              result.key,
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: TextStyle(
                                fontSize: 12,
                                fontWeight: FontWeight.w700,
                                color: AppColors.text,
                              ),
                            ),
                            const SizedBox(height: 4),
                            Text(
                              result.value,
                              style: TextStyle(
                                fontSize: 12,
                                height: 1.35,
                                color: AppColors.textMuted,
                              ),
                            ),
                          ],
                        ),
                      ),
                    ],
                  ),
                );
              }).toList(),
            );
          },
        ),
      ],
    );
  }

  List<MapEntry<String, String>> _parsePerVideoResults(String response) {
    if (!response.trimLeft().startsWith('Kết quả theo từng video:')) {
      return const [];
    }
    final labels = <String>[];
    final answers = <StringBuffer>[];
    for (final rawLine in response.split('\n')) {
      final line = rawLine.trim();
      if (line.startsWith('• ')) {
        final separator = line.indexOf(':', 2);
        if (separator <= 2 || separator >= line.length - 1) continue;
        labels.add(line.substring(2, separator).trim());
        answers.add(StringBuffer(line.substring(separator + 1).trim()));
      } else if (line.isNotEmpty && answers.isNotEmpty) {
        answers.last.write(' $line');
      }
    }
    return List.generate(
      labels.length,
      (index) => MapEntry(labels[index], answers[index].toString()),
    );
  }

  bool _looksLikeNegativeResult(String answer) {
    final value = answer.toLowerCase();
    return value.contains('không tìm thấy') ||
        value.contains('không phát hiện') ||
        value.contains('không có') ||
        value.contains('không thấy');
  }

  String _evidenceEventLabel(String value) => switch (value) {
    'fighting' || 'violence' => 'Fighting / violence',
    'fire_smoke' => 'Fire / smoke',
    'shooting' => 'Shooting',
    'weapon_drawn' || 'weapon_present' => 'Weapon detected',
    'knife_threat' || 'knife_present' => 'Knife / sharp weapon',
    'robbery_motorbike' => 'Motorbike robbery',
    'robbery_backpack' => 'Backpack robbery',
    'robbery_phone' => 'Phone robbery',
    'theft' || 'possible_theft' => 'Possible theft',
    'person_presence' || 'known_identity' => 'Person detected',
    _ => value.replaceAll('_', ' '),
  };

  Color _evidenceEventColor(String value) {
    if (const {
      'fighting',
      'violence',
      'fire_smoke',
      'shooting',
      'weapon_drawn',
      'weapon_present',
      'knife_threat',
      'knife_present',
    }.contains(value)) {
      return AppColors.danger;
    }
    if (value == 'theft' ||
        value == 'possible_theft' ||
        value.startsWith('robbery')) {
      return AppColors.warning;
    }
    return AppColors.teal;
  }

  IconData _evidenceObjectIcon(String value) => switch (value.toLowerCase()) {
    'fire' || 'smoke' => Icons.local_fire_department,
    'motorcycle' || 'motorbike' || 'scooter' => Icons.two_wheeler,
    'bicycle' || 'bike' => Icons.pedal_bike,
    'person' => Icons.person,
    'knife' ||
    'scissors' ||
    'dagger' ||
    'machete' => Icons.warning_amber_rounded,
    'gun' || 'pistol' || 'rifle' || 'weapon' => Icons.dangerous,
    'phone' || 'cell phone' => Icons.phone_android,
    'backpack' || 'bag' || 'handbag' => Icons.backpack,
    _ => Icons.label_outline,
  };

  String _evidenceObjectLabel(String value) => switch (value.toLowerCase()) {
    'fire' => 'Fire',
    'smoke' => 'Smoke',
    'motorcycle' || 'motorbike' || 'scooter' => 'Motorbike',
    'bicycle' || 'bike' => 'Bicycle',
    'person' => 'Person',
    'knife' || 'scissors' || 'dagger' || 'machete' => 'Knife',
    'gun' || 'pistol' || 'rifle' || 'weapon' => 'Weapon',
    'phone' || 'cell phone' => 'Phone',
    'backpack' || 'bag' || 'handbag' => 'Backpack',
    _ => value.replaceAll('_', ' '),
  };

  Widget _buildEvidenceBadges(QAEvidenceModel evidence) {
    final confidence = evidence.confidence;
    final confidenceColor = confidence == null
        ? AppColors.textMuted
        : confidence >= 0.80
        ? AppColors.success
        : confidence >= 0.50
        ? AppColors.warning
        : AppColors.danger;
    return Wrap(
      spacing: 6,
      runSpacing: 6,
      children: [
        if (evidence.eventType != null)
          _EvidenceBadge(
            icon: Icons.shield_outlined,
            label: _evidenceEventLabel(evidence.eventType!),
            color: _evidenceEventColor(evidence.eventType!),
          ),
        if (evidence.detectedLabel != null)
          _EvidenceBadge(
            icon: _evidenceObjectIcon(evidence.detectedLabel!),
            label: _evidenceObjectLabel(evidence.detectedLabel!),
            color: AppColors.teal,
          ),
        if (confidence != null)
          _EvidenceBadge(
            icon: Icons.verified,
            label: 'Confidence ${(confidence * 100).toStringAsFixed(1)}%',
            color: confidenceColor,
          ),
      ],
    );
  }

  Widget _buildEvidenceCard(QAEvidenceModel ev) {
    final hasImage = ev.snapshotPath.isNotEmpty;
    final sourceVideo = _videoForId(ev.sourceVideoId);
    final imageUrl = hasImage
        ? '${ApiConfig.baseUrl}/qa/evidences/${ev.id}/snapshot'
        : '';

    return Material(
      color: Colors.transparent,
      child: InkWell(
        onTap: () => _focusEvidence(ev),
        borderRadius: BorderRadius.circular(AppRadii.sm),
        child: Container(
          width: 280,
          padding: const EdgeInsets.all(8),
          decoration: BoxDecoration(
            color: AppColors.surfaceSubtle,
            borderRadius: BorderRadius.circular(AppRadii.sm),
            border: Border.all(color: AppColors.borderStrong),
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              if (sourceVideo != null) ...[
                Row(
                  children: [
                    Icon(
                      Icons.video_file_outlined,
                      size: 13,
                      color: AppColors.teal,
                    ),
                    const SizedBox(width: 4),
                    Expanded(
                      child: Text(
                        _videoDisplayName(sourceVideo),
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          fontSize: 11,
                          color: AppColors.tealDark,
                          fontWeight: FontWeight.w700,
                        ),
                      ),
                    ),
                  ],
                ),
                const SizedBox(height: 6),
              ],
              // Timestamp badge
              Container(
                padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 3),
                decoration: BoxDecoration(
                  color: Colors.black87,
                  borderRadius: BorderRadius.circular(AppRadii.sm),
                ),
                child: Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Icon(Icons.timer_outlined, size: 12, color: Colors.white),
                    const SizedBox(width: 4),
                    Text(
                      'Mốc: ${ev.formattedTimeRange}',
                      style: TextStyle(
                        color: Colors.white,
                        fontSize: 11,
                        fontWeight: FontWeight.bold,
                      ),
                    ),
                  ],
                ),
              ),
              const SizedBox(height: 6),

              // Snapshot Image Thumbnail
              ClipRRect(
                borderRadius: BorderRadius.circular(AppRadii.sm),
                child: hasImage
                    ? Image.network(
                        imageUrl,
                        height: 110,
                        width: double.infinity,
                        fit: BoxFit.cover,
                        errorBuilder: (context, error, stackTrace) => Container(
                          height: 110,
                          color: Colors.grey.shade300,
                          child: Center(
                            child: Icon(Icons.broken_image, color: Colors.grey),
                          ),
                        ),
                      )
                    : Container(
                        height: 110,
                        color: Colors.grey.shade200,
                        child: Center(
                          child: Icon(Icons.videocam, color: Colors.grey),
                        ),
                      ),
              ),
              if (ev.explanation != null && ev.explanation!.isNotEmpty) ...[
                const SizedBox(height: 6),
                Text(
                  ev.explanation!,
                  maxLines: 2,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(fontSize: 11, color: AppColors.textMuted),
                ),
              ],
              if (ev.eventType != null ||
                  ev.detectedLabel != null ||
                  ev.confidence != null) ...[
                const SizedBox(height: 6),
                _buildEvidenceBadges(ev),
              ],
              const SizedBox(height: 6),
              Row(
                children: [
                  Icon(
                    Icons.play_circle_outline,
                    size: 14,
                    color: AppColors.teal,
                  ),
                  const SizedBox(width: 4),
                  Text(
                    'Mở video tại ${ev.formattedTimeRange}',
                    style: TextStyle(
                      fontSize: 11,
                      color: AppColors.teal,
                      fontWeight: FontWeight.w600,
                    ),
                  ),
                ],
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildInputBar() {
    return Container(
      padding: const EdgeInsets.fromLTRB(24, 14, 24, 18),
      decoration: BoxDecoration(
        color: AppColors.surface,
        border: Border(top: BorderSide(color: AppColors.border)),
        boxShadow: [
          BoxShadow(
            color: Colors.black.withAlpha(10),
            blurRadius: 10,
            offset: const Offset(0, -2),
          ),
        ],
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              Icon(Icons.filter_alt_outlined, size: 14, color: AppColors.teal),
              const SizedBox(width: 5),
              Expanded(
                child: Text(
                  'Phạm vi: ${_scopeLabel()}',
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(
                    fontSize: 13,
                    fontWeight: FontWeight.w600,
                    color: AppColors.textMuted,
                  ),
                ),
              ),
            ],
          ),
          const SizedBox(height: 7),
          Row(
            children: [
              Expanded(
                child: TextField(
                  key: const ValueKey('qa-question-input'),
                  controller: _questionController,
                  decoration: InputDecoration(
                    hintText: context.tr('Đặt câu hỏi về video đã chọn...'),
                    hintStyle: TextStyle(
                      fontSize: 15,
                      color: AppColors.textSubtle,
                    ),
                    filled: true,
                    fillColor: AppColors.surfaceSubtle,
                    contentPadding: const EdgeInsets.symmetric(
                      horizontal: 16,
                      vertical: 12,
                    ),
                    border: OutlineInputBorder(
                      borderRadius: BorderRadius.circular(AppRadii.md),
                      borderSide: BorderSide(color: AppColors.border),
                    ),
                    enabledBorder: OutlineInputBorder(
                      borderRadius: BorderRadius.circular(AppRadii.md),
                      borderSide: BorderSide(color: AppColors.border),
                    ),
                    focusedBorder: OutlineInputBorder(
                      borderRadius: BorderRadius.circular(AppRadii.md),
                      borderSide: BorderSide(color: AppColors.teal, width: 1.5),
                    ),
                  ),
                  onSubmitted: (_) => _handleSend(),
                ),
              ),
              const SizedBox(width: 10),
              SizedBox(
                height: 52,
                width: 52,
                child: ElevatedButton(
                  key: const ValueKey('qa-send-question'),
                  onPressed: _sending ? null : () => _handleSend(),
                  style: ElevatedButton.styleFrom(
                    backgroundColor: AppColors.teal,
                    foregroundColor: Colors.white,
                    padding: EdgeInsets.zero,
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(AppRadii.md),
                    ),
                  ),
                  child: _sending
                      ? const SizedBox(
                          width: 18,
                          height: 18,
                          child: CircularProgressIndicator(
                            color: Colors.white,
                            strokeWidth: 2,
                          ),
                        )
                      : const Icon(Icons.arrow_upward_rounded, size: 21),
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }

  Color _getTypeColor(String type) {
    switch (type) {
      case 'threat':
        return AppColors.danger;
      case 'object_reasoning':
        return AppColors.teal;
      case 'attribute':
        return AppColors.warning;
      case 'identity':
        return AppColors.success;
      default:
        return AppColors.tealDark;
    }
  }

  String _getTypeName(String type) {
    switch (type) {
      case 'threat':
        return 'CẢNH BÁO NGUY HIỂM / VŨ KHÍ';
      case 'object_reasoning':
        return 'SUY LUẬN ĐỒ VẬT & TRỘM CẮP';
      case 'attribute':
        return 'NHẬN DẠNG MÀU ÁO & PHỤ KIỆN';
      case 'identity':
        return 'NHẬN DẠNG QUEN / LẠ';
      case 'count':
        return 'ĐẾM SỐ LƯỢNG NGƯỜI';
      case 'temporal':
        return 'ĐỊNH VỊ MỐC THỜI GIAN';
      default:
        return 'HỎI ĐÁP AN NINH';
    }
  }
}

class _EvidenceBadge extends StatelessWidget {
  const _EvidenceBadge({
    required this.icon,
    required this.label,
    required this.color,
  });

  final IconData icon;
  final String label;
  final Color color;

  @override
  Widget build(BuildContext context) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 5),
      decoration: BoxDecoration(
        color: color.withAlpha(AppColors.darkMode ? 45 : 20),
        borderRadius: BorderRadius.circular(999),
        border: Border.all(color: color.withAlpha(110)),
      ),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          Icon(icon, size: 13, color: color),
          const SizedBox(width: 4),
          Text(
            label,
            style: TextStyle(
              color: color,
              fontSize: 10,
              fontWeight: FontWeight.w800,
            ),
          ),
        ],
      ),
    );
  }
}

class _QAVideoPlayerCard extends StatefulWidget {
  const _QAVideoPlayerCard({
    super.key,
    required this.video,
    required this.displayName,
    required this.contentUrl,
    required this.isQueryTarget,
    required this.onSelectForQuery,
  });

  final QAUploadedVideoModel video;
  final String displayName;
  final String contentUrl;
  final bool isQueryTarget;
  final VoidCallback onSelectForQuery;

  @override
  State<_QAVideoPlayerCard> createState() => _QAVideoPlayerCardState();
}

class _QAVideoPlayerCardState extends State<_QAVideoPlayerCard> {
  late final Player _player;
  late final VideoController _controller;
  bool _loading = true;
  String? _error;
  bool _isPlaying = false;
  Duration _position = Duration.zero;
  Duration _duration = Duration.zero;
  StreamSubscription? _playingSub;
  StreamSubscription? _positionSub;
  StreamSubscription? _durationSub;
  StreamSubscription? _bufferingSub;
  StreamSubscription? _errorSub;

  @override
  void initState() {
    super.initState();
    _player = Player();
    _controller = VideoController(_player);

    _playingSub = _player.stream.playing.listen((playing) {
      if (mounted) setState(() => _isPlaying = playing);
    });
    _positionSub = _player.stream.position.listen((pos) {
      if (mounted) setState(() => _position = pos);
    });
    _durationSub = _player.stream.duration.listen((dur) {
      if (mounted) {
        setState(() {
          _duration = dur;
          if (_loading && dur > Duration.zero) _loading = false;
        });
      }
    });
    _bufferingSub = _player.stream.buffering.listen((buffering) {
      if (mounted && !buffering && _loading) {
        setState(() => _loading = false);
      }
    });
    _errorSub = _player.stream.error.listen((err) {
      if (mounted && err.isNotEmpty) {
        setState(() {
          _loading = false;
          _error = 'Lỗi phát video: $err';
        });
      }
    });

    _openVideo();
  }

  @override
  void didUpdateWidget(covariant _QAVideoPlayerCard oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.contentUrl != widget.contentUrl) {
      _openVideo();
    }
  }

  Future<void> _openVideo() async {
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      await _player.open(Media(widget.contentUrl), play: false);
      if (mounted) setState(() => _loading = false);
    } catch (e) {
      if (mounted) {
        setState(() {
          _loading = false;
          _error = 'Không thể phát video này';
        });
      }
    }
  }

  Future<void> seekTo(Duration position) async {
    await _player.seek(position);
    await _player.play();
  }

  Future<void> _openFullscreen() async {
    await Navigator.of(context, rootNavigator: true).push(
      PageRouteBuilder<void>(
        opaque: true,
        transitionDuration: const Duration(milliseconds: 180),
        pageBuilder: (_, __, ___) => _FullscreenVideoPage(
          player: _player,
          controller: _controller,
          title: widget.displayName,
        ),
        transitionsBuilder: (_, animation, __, child) =>
            FadeTransition(opacity: animation, child: child),
      ),
    );
  }

  String _formatDuration(Duration d) {
    final m = d.inMinutes.remainder(60).toString().padLeft(2, '0');
    final s = d.inSeconds.remainder(60).toString().padLeft(2, '0');
    return '$m:$s';
  }

  @override
  void dispose() {
    _playingSub?.cancel();
    _positionSub?.cancel();
    _durationSub?.cancel();
    _bufferingSub?.cancel();
    _errorSub?.cancel();
    _player.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final statusColor = widget.video.isCompleted
        ? AppColors.success
        : widget.video.isFailed
        ? AppColors.danger
        : AppColors.warning;

    return DecoratedBox(
      decoration: BoxDecoration(
        color: Colors.black,
        borderRadius: BorderRadius.circular(AppRadii.sm),
        border: Border.all(
          color: widget.isQueryTarget ? AppColors.teal : Colors.white24,
          width: widget.isQueryTarget ? 2 : 1,
        ),
      ),
      child: ClipRRect(
        borderRadius: BorderRadius.circular(AppRadii.sm),
        child: Column(
          children: [
            Container(
              height: 36,
              padding: const EdgeInsets.only(left: 10, right: 4),
              color: const Color(0xFF121B24),
              child: Row(
                children: [
                  Container(
                    width: 7,
                    height: 7,
                    decoration: BoxDecoration(
                      color: statusColor,
                      shape: BoxShape.circle,
                    ),
                  ),
                  const SizedBox(width: 7),
                  Expanded(
                    child: Text(
                      widget.displayName,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(
                        color: Colors.white,
                        fontSize: 11,
                        fontWeight: FontWeight.w600,
                      ),
                    ),
                  ),
                  if (widget.isQueryTarget)
                    Padding(
                      padding: const EdgeInsets.symmetric(horizontal: 6),
                      child: Text(
                        'ĐANG CHỌN',
                        style: TextStyle(
                          color: AppColors.teal,
                          fontSize: 9,
                          fontWeight: FontWeight.w800,
                        ),
                      ),
                    )
                  else
                    IconButton(
                      onPressed: widget.onSelectForQuery,
                      tooltip: 'Chỉ hỏi trên video này',
                      icon: const Icon(
                        Icons.filter_center_focus,
                        color: Colors.white70,
                        size: 17,
                      ),
                    ),
                ],
              ),
            ),
            Expanded(
              child: Stack(
                fit: StackFit.expand,
                children: [
                  Video(controller: _controller, fit: BoxFit.contain),
                  if (_loading)
                    const Center(
                      child: CircularProgressIndicator(strokeWidth: 2),
                    ),
                  if (_error != null)
                    ColoredBox(
                      color: Colors.black87,
                      child: Center(
                        child: Padding(
                          padding: const EdgeInsets.all(12),
                          child: Text(
                            _error!,
                            textAlign: TextAlign.center,
                            style: const TextStyle(
                              color: Colors.white70,
                              fontSize: 11,
                            ),
                          ),
                        ),
                      ),
                    ),
                  if (!_loading && _error == null)
                    Positioned.fill(
                      child: Material(
                        color: Colors.transparent,
                        child: InkWell(
                          onTap: () => _player.playOrPause(),
                          child: Stack(
                            children: [
                              // Play/Pause center button when paused
                              if (!_isPlaying)
                                Center(
                                  child: Container(
                                    padding: const EdgeInsets.all(12),
                                    decoration: BoxDecoration(
                                      color: Colors.black54,
                                      shape: BoxShape.circle,
                                    ),
                                    child: const Icon(
                                      Icons.play_arrow_rounded,
                                      size: 32,
                                      color: Colors.white,
                                    ),
                                  ),
                                ),
                              // Bottom controls bar
                              Positioned(
                                left: 0,
                                right: 0,
                                bottom: 0,
                                child: Container(
                                  padding: const EdgeInsets.symmetric(
                                    horizontal: 8,
                                    vertical: 4,
                                  ),
                                  decoration: const BoxDecoration(
                                    gradient: LinearGradient(
                                      begin: Alignment.bottomCenter,
                                      end: Alignment.topCenter,
                                      colors: [
                                        Colors.black87,
                                        Colors.transparent,
                                      ],
                                    ),
                                  ),
                                  child: Row(
                                    children: [
                                      IconButton(
                                        padding: EdgeInsets.zero,
                                        constraints: const BoxConstraints(),
                                        iconSize: 18,
                                        color: Colors.white,
                                        icon: Icon(
                                          _isPlaying
                                              ? Icons.pause_rounded
                                              : Icons.play_arrow_rounded,
                                        ),
                                        onPressed: () => _player.playOrPause(),
                                      ),
                                      const SizedBox(width: 6),
                                      Expanded(
                                        child: _duration > Duration.zero
                                            ? SliderTheme(
                                                data: SliderThemeData(
                                                  thumbShape:
                                                      const RoundSliderThumbShape(
                                                        enabledThumbRadius: 4,
                                                      ),
                                                  trackHeight: 2,
                                                  activeTrackColor:
                                                      AppColors.teal,
                                                  inactiveTrackColor:
                                                      Colors.white24,
                                                  thumbColor: AppColors.teal,
                                                  overlayShape:
                                                      SliderComponentShape.noOverlay,
                                                ),
                                                child: Slider(
                                                  value: _position.inMilliseconds
                                                      .clamp(
                                                        0,
                                                        _duration
                                                            .inMilliseconds,
                                                      )
                                                      .toDouble(),
                                                  max: _duration.inMilliseconds
                                                      .toDouble(),
                                                  onChanged: (val) {
                                                    _player.seek(
                                                      Duration(
                                                        milliseconds:
                                                            val.round(),
                                                      ),
                                                    );
                                                  },
                                                ),
                                              )
                                            : const SizedBox.shrink(),
                                      ),

                                      const SizedBox(width: 6),
                                      Text(
                                        '${_formatDuration(_position)} / ${_formatDuration(_duration)}',
                                        style: const TextStyle(
                                          color: Colors.white70,
                                          fontSize: 10,
                                        ),
                                      ),

                                      const SizedBox(width: 6),
                                      IconButton(
                                        padding: EdgeInsets.zero,
                                        constraints: const BoxConstraints(),
                                        iconSize: 18,
                                        color: Colors.white,
                                        icon: const Icon(
                                          Icons.fullscreen_rounded,
                                        ),
                                        onPressed: _openFullscreen,
                                      ),
                                    ],
                                  ),
                                ),
                              ),
                            ],
                          ),
                        ),
                      ),
                    ),
                ],
              ),
            ),
          ],
        ),
      ),
    );
  }
}


/// Màn hình xem video toàn màn hình (giống YouTube).
class _FullscreenVideoPage extends StatefulWidget {
  const _FullscreenVideoPage({
    required this.player,
    required this.controller,
    required this.title,
  });

  final Player player;
  final VideoController controller;
  final String title;

  @override
  State<_FullscreenVideoPage> createState() => _FullscreenVideoPageState();
}

class _FullscreenVideoPageState extends State<_FullscreenVideoPage> {
  bool _showControls = true;
  Timer? _hideTimer;

  @override
  void initState() {
    super.initState();
    SystemChrome.setEnabledSystemUIMode(SystemUiMode.immersiveSticky);
    SystemChrome.setPreferredOrientations(const [
      DeviceOrientation.landscapeLeft,
      DeviceOrientation.landscapeRight,
    ]);
    _scheduleHide();
  }

  @override
  void dispose() {
    _hideTimer?.cancel();
    SystemChrome.setEnabledSystemUIMode(SystemUiMode.edgeToEdge);
    SystemChrome.setPreferredOrientations(DeviceOrientation.values);
    super.dispose();
  }

  void _scheduleHide() {
    _hideTimer?.cancel();
    _hideTimer = Timer(const Duration(seconds: 3), () {
      if (mounted && widget.player.state.playing) {
        setState(() => _showControls = false);
      }
    });
  }

  void _toggleControls() {
    setState(() => _showControls = !_showControls);
    if (_showControls) _scheduleHide();
  }

  String _fmt(Duration d) {
    final h = d.inHours;
    final m = d.inMinutes.remainder(60).toString().padLeft(2, '0');
    final s = d.inSeconds.remainder(60).toString().padLeft(2, '0');
    return h > 0 ? '$h:$m:$s' : '$m:$s';
  }

  @override
  Widget build(BuildContext context) {
    final player = widget.player;
    return CallbackShortcuts(
      bindings: {
        const SingleActivator(LogicalKeyboardKey.escape): () =>
            Navigator.of(context).pop(),
        const SingleActivator(LogicalKeyboardKey.space): () =>
            player.playOrPause(),
      },
      child: Focus(
        autofocus: true,
        child: Scaffold(
          backgroundColor: Colors.black,
          body: GestureDetector(
            behavior: HitTestBehavior.opaque,
            onTap: _toggleControls,
            child: Stack(
              fit: StackFit.expand,
              children: [
                Video(
                  controller: widget.controller,
                  fit: BoxFit.contain,
                  controls: NoVideoControls,
                ),
                AnimatedOpacity(
                  opacity: _showControls ? 1 : 0,
                  duration: const Duration(milliseconds: 200),
                  child: IgnorePointer(
                    ignoring: !_showControls,
                    child: Stack(
                      children: [
                        // Thanh trên: nút đóng + tên video
                        Positioned(
                          left: 0,
                          right: 0,
                          top: 0,
                          child: Container(
                            padding: const EdgeInsets.symmetric(
                              horizontal: 8,
                              vertical: 8,
                            ),
                            decoration: const BoxDecoration(
                              gradient: LinearGradient(
                                begin: Alignment.topCenter,
                                end: Alignment.bottomCenter,
                                colors: [Colors.black87, Colors.transparent],
                              ),
                            ),
                            child: SafeArea(
                              bottom: false,
                              child: Row(
                                children: [
                                  IconButton(
                                    color: Colors.white,
                                    tooltip: 'Đóng',
                                    icon: const Icon(Icons.arrow_back_rounded),
                                    onPressed: () =>
                                        Navigator.of(context).pop(),
                                  ),
                                  Expanded(
                                    child: Text(
                                      widget.title,
                                      maxLines: 1,
                                      overflow: TextOverflow.ellipsis,
                                      style: const TextStyle(
                                        color: Colors.white,
                                        fontSize: 15,
                                        fontWeight: FontWeight.w600,
                                      ),
                                    ),
                                  ),
                                ],
                              ),
                            ),
                          ),
                        ),
                        // Nút play/pause ở giữa
                        Center(
                          child: StreamBuilder<bool>(
                            stream: player.stream.playing,
                            initialData: player.state.playing,
                            builder: (context, snap) {
                              final playing = snap.data ?? false;
                              return IconButton(
                                iconSize: 56,
                                color: Colors.white,
                                style: IconButton.styleFrom(
                                  backgroundColor: Colors.black45,
                                ),
                                icon: Icon(
                                  playing
                                      ? Icons.pause_rounded
                                      : Icons.play_arrow_rounded,
                                ),
                                onPressed: () {
                                  player.playOrPause();
                                  _scheduleHide();
                                },
                              );
                            },
                          ),
                        ),
                        // Thanh dưới: seek + thời gian + thu nhỏ
                        Positioned(
                          left: 0,
                          right: 0,
                          bottom: 0,
                          child: Container(
                            padding: const EdgeInsets.symmetric(
                              horizontal: 12,
                              vertical: 8,
                            ),
                            decoration: const BoxDecoration(
                              gradient: LinearGradient(
                                begin: Alignment.bottomCenter,
                                end: Alignment.topCenter,
                                colors: [Colors.black87, Colors.transparent],
                              ),
                            ),
                            child: SafeArea(
                              top: false,
                              child: StreamBuilder<Duration>(
                                stream: player.stream.duration,
                                initialData: player.state.duration,
                                builder: (context, durSnap) {
                                  final duration =
                                      durSnap.data ?? Duration.zero;
                                  return StreamBuilder<Duration>(
                                    stream: player.stream.position,
                                    initialData: player.state.position,
                                    builder: (context, posSnap) {
                                      final position =
                                          posSnap.data ?? Duration.zero;
                                      final maxMs = duration.inMilliseconds
                                          .toDouble();
                                      return Row(
                                        children: [
                                          Text(
                                            _fmt(position),
                                            style: const TextStyle(
                                              color: Colors.white,
                                              fontSize: 12,
                                            ),
                                          ),
                                          Expanded(
                                            child: SliderTheme(
                                              data: SliderThemeData(
                                                trackHeight: 3,
                                                thumbShape:
                                                    const RoundSliderThumbShape(
                                                      enabledThumbRadius: 6,
                                                    ),
                                                activeTrackColor:
                                                    AppColors.teal,
                                                inactiveTrackColor:
                                                    Colors.white24,
                                                thumbColor: AppColors.teal,
                                                overlayShape: SliderComponentShape
                                                    .noOverlay,
                                              ),
                                              child: Slider(
                                                value: position.inMilliseconds
                                                    .clamp(
                                                      0,
                                                      duration.inMilliseconds,
                                                    )
                                                    .toDouble(),
                                                max: maxMs > 0 ? maxMs : 1,
                                                onChanged: (v) {
                                                  player.seek(
                                                    Duration(
                                                      milliseconds: v.round(),
                                                    ),
                                                  );
                                                  _scheduleHide();
                                                },
                                              ),
                                            ),
                                          ),
                                          Text(
                                            _fmt(duration),
                                            style: const TextStyle(
                                              color: Colors.white70,
                                              fontSize: 12,
                                            ),
                                          ),
                                          const SizedBox(width: 8),
                                          IconButton(
                                            color: Colors.white,
                                            icon: const Icon(
                                              Icons.fullscreen_exit_rounded,
                                            ),
                                            onPressed: () =>
                                                Navigator.of(context).pop(),
                                          ),
                                        ],
                                      );
                                    },
                                  );
                                },
                              ),
                            ),
                          ),
                        ),
                      ],
                    ),
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}