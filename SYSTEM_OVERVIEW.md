# TỔNG QUAN KIẾN TRÚC & HỆ THỐNG AI SURVEILLANCE SYSTEM

Tài liệu này tổng hợp toàn bộ thông tin kiến trúc, tính năng, luồng xử lý video, các mô hình AI, danh mục API và vai trò của từng tệp mã nguồn trong dự án **AI Surveillance System** (Backend FastAPI + Frontend Flutter).

---

## 1. CÁC CHỨC NĂNG CHÍNH CỦA ỨNG DỤNG

### 1.1. Đăng ký & Quản lý thành viên (Member Management & Face Enrollment)
* **Đăng ký thành viên:** Nhập họ tên, tải lên nhiều ảnh khuôn mặt chất lượng cao (từ thư viện hoặc webcam).
* **Tiền xử lý & Trích xuất đặc trưng:** Tự động phát hiện khuôn mặt, căn chỉnh góc xoay, cắt khuôn mặt (Face Cropping) và trích xuất vector embedding 512 chiều bằng InsightFace.
* **Quản lý thư viện:** Liệt kê danh sách thành viên đã đăng ký, xem số lượng ảnh mẫu, xem ảnh gốc, và xóa thành viên cùng các embedding liên quan.

### 1.2. Giám sát luồng Camera trực tiếp theo thời gian thực (Live Stream Surveillance)
* **Quản lý Camera:** Thêm, sửa, xóa, kiểm tra kết nối nguồn phát (Webcam nội bộ, RTSP IP Camera, tệp video giả lập luồng).
* **Giám sát trực tiếp:** Khởi động/dừng phiên giám sát (`surveillance_sessions`), truyền luồng khung hình chú thích (Annotated Frames) về Flutter UI.
* **Nhận dạng đối tượng:** Phát hiện người (YOLOv8), gán ID bám đuôi liên tục qua các khung hình (ByteTrack), nhận dạng người quen (Known), người lạ (Unknown) hoặc ảnh chất lượng thấp (Low Quality).
* **Bộ đệm nhận dạng ổn định (Recognition Buffer):** Yêu cầu xác nhận qua nhiều khung hình liên tiếp trước khi kết luận trạng thái nhận diện, chống nhấp nháy (flickering).

### 1.3. Thiết lập Vùng cấm & Giám sát xâm nhập (Restricted Zones / Geo-fencing)
* **Vẽ vùng cấm:** Cho phép vẽ đa giác tùy biến (Polygon) trực tiếp trên khung hình camera tại giao diện Flutter.
* **Kiểm tra xâm nhập:** Sử dụng thuật toán Point-in-Polygon (Ray Casting) để kiểm tra tọa độ chân của người nằm trong hay ngoài vùng hạn chế.
* **Cảnh báo xâm nhập & Lảng vảng:** Kích hoạt cảnh báo khi người lạ bước vào vùng cấm hoặc lảng vảng (loitering) vượt quá thời gian cho phép.

### 1.4. Phát hiện Mối đe dọa An ninh & Hành vi Bạo lực (Threat & Action Detection)
* **Vũ khí & Vật thể nguy hiểm:** Phát hiện dao (`knife`), súng ngắn/dài (`gun`, `pistol`, `rifle`), gậy gộc.
* **Sự cố cháy nổ:** Phát hiện lửa (`fire`) và khói (`smoke`) trong khu vực giám sát.
* **Hành vi bạo lực & Tội phạm:**
  * Đánh nhau, ẩu đả (`fighting`, `violence`).
  * Cướp giật balo, túi xách (`robbery_backpack`).
  * Cướp điện thoại (`robbery_phone`).
  * Trộm cắp xe máy / xe đạp (`theft`, `robbery_motorbike`).
  * Bắn súng (`shooting`).

### 1.5. Nhật ký, Cảnh báo & Lưu vết bằng chứng (Logs, Alerts & Evidences)
* **Nhật ký nhận diện (`detection_logs`):** Ghi lại mọi lần phát hiện người, kèm độ tương đồng (similarity), ID thành viên, track ID và ảnh chụp tức thời (snapshot).
* **Cảnh báo an ninh (`alerts`):** Bật thông báo đẩy lên UI khi có người lạ, vi phạm vùng cấm, hoặc xuất hiện mối đe dọa; hỗ trợ đánh dấu đã đọc (`is_read`).
* **Sự kiện an ninh gộp (`security_events`):** Gom các mối đe dọa liên tục thành sự kiện có mốc thời gian bắt đầu (`start_timestamp`), kết thúc (`end_timestamp`), snapshot tiêu biểu, và hộp giới hạn (Bounding Box).

### 1.6. Phân tích Video Ngoại tuyến (Batch Video Analysis)
* Cho phép tải lên tệp video để quét toàn bộ dữ liệu lịch sử trong nền (Background Job).
* Trả về kết quả phân tích thống kê theo khung hình, số sự kiện an ninh và bằng chứng snapshot.

### 1.7. Hỏi đáp Video An ninh thông minh (Surveillance Video QA / VQA RAG)
* **Hỏi đáp ngôn ngữ tự nhiên:** Người dùng hỏi bằng tiếng Việt hoặc tiếng Anh về các sự kiện trong video (ví dụ: *"Có ai mặc áo đỏ không?", "Có vụ đánh nhau nào không?", "Xe máy bị trộm lúc nào?"*).
* **Lập chỉ mục video chuyên sâu (Video Indexing):** Tải video lên phiên hỏi đáp, trích xuất khung hình định kỳ, phân tích màu sắc trang phục (áo, quần), hướng di chuyển, phát hiện vật thể, hành vi và lưu vào Database.
* **Suy diễn ngữ nghĩa (RAG Engine):** Sử dụng Google Gemini 3.6 Flash (kèm bộ phân tích cục bộ Fallback) để phân tích ý định (Intent), truy vấn các bảng dữ liệu an ninh liên quan, và tổng hợp câu trả lời tiếng Việt chính xác.
* **Bằng chứng thị giác (Visual Evidence):** Trả về thẻ bằng chứng kèm ảnh snapshot có khoanh vùng đối tượng (Bounding Box), loại sự kiện, độ tin cậy (Confidence %) và nút nhảy đến đúng mốc thời gian video.
* **Trình phát Video trực tuyến:** Tích hợp trình phát video tùy biến hỗ trợ HTTP Range Streaming (chuẩn 206 Partial Content), cho phép tua mượt mà cả với các video quay màn hình có metadata `moov` ở cuối file.

---

## 2. KIẾN TRÚC XỬ LÝ VIDEO ĐẦU VÀO (VIDEO INGESTION & PIPELINE)

Hệ thống có 3 đường ống (pipeline) xử lý video riêng biệt tối ưu hóa cho từng mục đích:

```
                                      +-------------------------------+
                                      |     NGUỒN VIDEO ĐẦU VÀO       |
                                      +-------------------------------+
                                          /           |           \
                                         /            |            \
                                  (Live RTSP/Cam) (Batch File)  (Video QA Upload)
                                       /              |              \
                                      v               v               v
                        +------------------+ +------------------+ +-----------------------+
                        | PIPELINE 1: LIVE | | PIPELINE 2: BATCH| | PIPELINE 3: VIDEO QA  |
                        | SurveillanceMgr  | | VideoAnalysisMgr | | QA Video Indexing Mgr |
                        +------------------+ +------------------+ +-----------------------+
```

### 2.1. Pipeline 1: Giám sát luồng Realtime (Live Stream Surveillance)
1. **Nạp luồng (`webcam.py`):** Mở camera qua OpenCV (`cv2.VideoCapture`), đọc luồng frame liên tục trong luồng worker riêng biệt.
2. **Theo dõi đối tượng (`person_tracker.py`):** YOLOv8 phát hiện người (`class 0`), ByteTrack gán `track_id` duy nhất cho từng người qua các frame.
3. **Nhận dạng khuôn mặt (`analysis_engine.py` + `face_recognizer.py`):**
   * Cắt vùng đầu/thân trên của người theo bounding box.
   * InsightFace (`det_10g`) phát hiện khuôn mặt và (`w600k_r50`) trích xuất embedding 512D.
   * Tính Cosine Similarity với thư viện khuôn mặt đã nạp trong bộ nhớ RAM (`gallery_service.py`).
4. **Bộ đệm xác nhận (`recognition_buffer.py`):** Tích lũy kết quả qua cửa sổ $N$ frame. Chỉ xác nhận trạng thái (`known`, `unknown`, `low_quality`) khi độ tin cậy vượt ngưỡng quy định.
5. **Kiểm tra vùng cấm (`zone_service.py`):** Kiểm tra vị trí chân (`(x1+x2)/2, y2`) có nằm trong đa giác vùng cấm hay không.
6. **Thu thập & Gom sự kiện an ninh (`temporary_event_collector.py` & `security_event_aggregator.py`):**
   * Buffer sự kiện tạm thời trong bộ nhớ để tránh thắt cổ chai I/O đĩa.
   * Định kỳ gom các chuỗi frame có cùng sự cố thành `security_events` và lưu vào SQLite.
7. **Phát luồng & Cảnh báo:** Đẩy frame đã chú thích (Bounding boxes, Tên, Trạng thái) về endpoint `/surveillance/frame` và gửi cảnh báo vào bảng `alerts`.

### 2.2. Pipeline 2: Phân tích Video Ngoại tuyến (Batch Offline Video Analysis)
1. Tiếp nhận file tải lên qua `/video-analysis`.
2. Tạo tác vụ nền (`video_analysis_manager.py`), giải mã video theo tốc độ lấy mẫu cố định (ví dụ: 1 frame/giây).
3. Chạy qua chuỗi mô hình: Người -> Nhận diện mặt -> Kiểm tra vùng cấm -> Mối đe dọa.
4. Ghi nhận nhật ký và snapshot kết quả vào thư mục `data/snapshots/`.

### 2.3. Pipeline 3: Lập chỉ mục & Phân tích chuyên sâu cho Video QA (Video QA Indexing Pipeline)
1. **Tiếp nhận & Quản lý Job (`qa_video_index_manager.py`):** Lưu video vào `temp_uploads/`, đưa vào hàng đợi `qa_uploaded_videos`.
2. **Lấy mẫu khung hình thích ứng (Sampling):**
   * Sử dụng hàm `calculate_sampling()` tính toán bước nhảy khung hình dựa trên FPS gốc và tổng thời lượng video (đảm bảo không bỏ sót chuyển động nhanh nhưng không làm tràn bộ nhớ).
3. **Phân tích chi tiết từng khung hình (`frame_indexer_service.py`):**
   * **Bám vết người & đối tượng:** YOLOv8 phát hiện người, phương tiện (xe máy, xe đạp), đồ đạc (balo, túi xách, điện thoại), vũ khí (dao, súng), lửa, khói.
   * **Phân tích thuộc tính (`attribute_extractor.py`):**
     * Cắt thân trên (Upper body) và thân dưới (Lower body).
     * Thuật toán `ColorAnalyzer` trong không gian màu **HSV** phân tích màu áo và màu quần chiếm ưu thế (Đỏ, Xanh, Đen, Trắng, Vàng, v.v.).
     * Tính toán hướng di chuyển (Movement Direction) và vận tốc điểm ảnh (Pixel velocity).
   * **Xác thực hành vi chuyển động (`action_detector.py`):**
     * Kết hợp mô hình VideoMAE (hoặc thuật toán Heuristic không-thời gian) để nhận diện các tương tác: Đánh nhau (`fighting`), Giật đồ (`robbery`), Cướp xe (`theft`).
4. **Lưu trữ dữ liệu có cấu trúc:**
   * Lưu frame vào bảng `video_frames`.
   * Lưu thực thể và thuộc tính vào bảng `detected_entities`.
   * Lưu các phát hiện nguy hiểm vào bảng `danger_threats`.
   * Lưu sự kiện an ninh gộp vào bảng `security_events`.
5. **Truy vấn & Trả lời (RAG Pipeline):**
   * Nhận câu hỏi từ người dùng -> Dịch thuật & Nhận diện loại câu hỏi (`identity`, `attribute`, `threat`, `temporal`, `count`, `general`).
   * Lọc SQL kết hợp nhiều tiêu chí trên database.
   * Gọi Gemini 3.6 Flash tổng hợp giải thích và chọn lọc bằng chứng hình ảnh (Evidences) đính kèm.

---

## 3. CÁC MÔ HÌNH AI & THUẬT TOÁN SỬ DỤNG

| Mô hình / Thuật toán | Nguồn gốc / Trọng số | Nhiệm vụ chính trong hệ thống |
| :--- | :--- | :--- |
| **YOLOv8 Nano (`yolov8n.pt`)** | Ultralytics PyTorch | - Phát hiện người (Class 0).<br>- Phát hiện vật thể an ninh: Balo, túi xách, điện thoại, xe máy, xe đạp, dao, kéo, súng, lửa, khói. |
| **ByteTrack** | `bytetrack.yaml` (YOLO integration) | - Theo dõi chuyển động đa đối tượng liên khung hình (Multi-Object Tracking).<br>- Giữ ổn định `track_id` cho từng người khi di chuyển, khuất tầm nhìn ngắn hạn. |
| **InsightFace (`buffalo_l`)** | ONNX Runtime Models | Gói mô hình thị giác khuôn mặt hàng đầu: |
| ↳ **`det_10g.onnx`** | RetinaFace / SCRFD | Phát hiện vị trí khuôn mặt chính xác ngay cả khi bị nghiêng hoặc ánh sáng yếu. |
| ↳ **`face_recognition_sface_2021dec.onnx`** | SFace (ResNet-50) | Trích xuất vector đặc trưng khuôn mặt chuẩn hóa 128 chiều (`embedding`). |
| ↳ **`2d106det.onnx`** | Landmark Detector | Xác định 106 điểm mốc trên khuôn mặt để căn chỉnh (Alignment) trước khi nhận dạng. |
| **Cosine Similarity Matching** | Thuật toán vector đại số tuyến tính | So sánh khoảng cách góc giữa vector khuôn mặt quan sát được với thư viện mẫu. Ngưỡng nhận dạng chuẩn: $\ge 0.40$ (hoặc tùy biến trong cấu hình). |
| **Recognition Buffer** | Thuật toán cửa sổ thời gian trượt | Tích lũy kết quả nhận diện khuôn mặt qua nhiều frame để loại bỏ hiện tượng nhấp nháy (Flickering). |
| **VideoMAE (Small)** | `MCG-NJU/videomae-small-finetuned-kinetics` (HuggingFace) | Phân tích chuỗi 16 khung hình không-thời gian (Spatiotemporal) để nhận dạng hành động phức tạp: Đánh nhau, giật đồ, tấn công. *(Tự động chuyển sang Spatial-Temporal Heuristics nếu chạy offline).* |
| **HSV Color Classifier** | Xử lý ảnh OpenCV (ColorAnalyzer) | Chuyển đổi vùng áo và quần sang không gian màu HSV, dùng mặt nạ phân đoạn 12 gam màu cơ bản để xác định màu trang phục. |
| **Ray Casting Polygon** | Thuật toán hình học máy tính | Xác định điểm neo của đối tượng có nằm trong đa giác vùng cấm hay không để kích hoạt cảnh báo xâm nhập. |
| **Gemini 3.6 Flash** | Google Gemini API (REST) | Mô hình ngôn ngữ lớn (LLM) đảm nhiệm lý luận an ninh (Security Reasoning), phân tích ngữ nghĩa câu hỏi tự nhiên và trích xuất bằng chứng cho Video QA. |

---

## 4. TỔNG HỢP TOÀN BỘ API BACKEND (36 ENDPOINTS)

Hệ thống cung cấp 36 endpoint RESTful xây dựng bằng FastAPI, hỗ trợ CORS đầy đủ:

### 4.1. Hệ thống & Giám sát tài nguyên (System)
| Method | Endpoint | Mô tả chức năng |
| :--- | :--- | :--- |
| `GET` | `/health` | Kiểm tra tình trạng sống của dịch vụ backend (Liveness probe). |
| `GET` | `/health/readiness` | Kiểm tra chi tiết trạng thái sẵn sàng: Database, Mô hình AI, Bộ nhớ, Thư mục lưu trữ. |

### 4.2. Quản lý Thành viên & Khuôn mặt (Members)
| Method | Endpoint | Mô tả chức năng |
| :--- | :--- | :--- |
| `POST` | `/members/register` | Đăng ký thành viên mới kèm danh sách ảnh khuôn mặt mẫu. |
| `GET` | `/members` | Lấy danh sách toàn bộ thành viên đã đăng ký. |
| `GET` | `/members/{member_id}` | Xem thông tin chi tiết một thành viên và số ảnh mẫu. |
| `DELETE` | `/members/{member_id}` | Xóa thành viên, ảnh và các vector embedding tương ứng. |

### 4.3. Quản lý Camera (Cameras)
| Method | Endpoint | Mô tả chức năng |
| :--- | :--- | :--- |
| `POST` | `/cameras` | Tạo cấu hình camera mới (Tên, Nguồn RTSP/Webcam index, Vị trí). |
| `GET` | `/cameras` | Lấy danh sách tất cả camera trong hệ thống. |
| `GET` | `/cameras/{camera_id}` | Lấy chi tiết cấu hình của một camera. |
| `PATCH` | `/cameras/{camera_id}` | Cập nhật thông tin camera (Đổi tên, nguồn, bật/tắt). |
| `DELETE` | `/cameras/{camera_id}` | Xóa camera khỏi hệ thống. |
| `POST` | `/cameras/{camera_id}/test` | Thử kết nối đến camera để kiểm tra nguồn phát hợp lệ hay không. |
| `GET` | `/cameras/{camera_id}/snapshot` | Lấy nhanh một khung hình tức thời từ camera được chỉ định. |

### 4.4. Giám sát Luồng trực tiếp (Live Surveillance)
| Method | Endpoint | Mô tả chức năng |
| :--- | :--- | :--- |
| `POST` | `/surveillance/start` | Khởi chạy phiên giám sát thời gian thực trên một camera. |
| `POST` | `/surveillance/stop` | Dừng phiên giám sát đang hoạt động. |
| `GET` | `/surveillance/status` | Lấy trạng thái giám sát hiện tại (Đang chạy/Dừng, FPS, Frame đã xử lý). |
| `GET` | `/surveillance/latest` | Lấy các kết quả nhận diện và cảnh báo mới nhất của phiên hiện tại. |
| `GET` | `/surveillance/frame` | Lấy khung hình mới nhất đã được vẽ Bounding Box và thông tin nhận dạng. |

### 4.5. Nhật ký Nhận dạng & Sự kiện An ninh (Logs)
| Method | Endpoint | Mô tả chức năng |
| :--- | :--- | :--- |
| `GET` | `/logs` | Lấy danh sách lịch sử nhận dạng (`detection_logs`), hỗ trợ lọc theo ngày, camera, trạng thái. |
| `GET` | `/logs/latest` | Lấy các bản ghi nhật ký mới nhất theo thời gian thực. |
| `GET` | `/logs/security-events` | Lấy danh sách các sự kiện an ninh gộp (`security_events`). |
| `GET` | `/logs/security-events/{event_id}/snapshot` | Tải ảnh snapshot bằng chứng của một sự kiện an ninh. |
| `DELETE` | `/logs/all` | Xóa sạch toàn bộ lịch sử nhận diện và sự kiện. |
| `DELETE` | `/logs/{log_id}` | Xóa một bản ghi nhật ký cụ thể. |

### 4.6. Cảnh báo An ninh (Alerts)
| Method | Endpoint | Mô tả chức năng |
| :--- | :--- | :--- |
| `GET` | `/alerts` | Lấy danh sách các cảnh báo vi phạm an ninh. |
| `GET` | `/alerts/latest` | Lấy danh sách cảnh báo mới nhất chưa xử lý. |
| `GET` | `/alerts/{alert_id}` | Xem chi tiết một cảnh báo an ninh. |
| `PATCH` | `/alerts/{alert_id}/read` | Đánh dấu cảnh báo là đã đọc/đã xử lý. |
| `DELETE` | `/alerts/all` | Xóa tất cả cảnh báo trong hệ thống. |
| `DELETE` | `/alerts/{alert_id}` | Xóa một cảnh báo cụ thể. |
| `GET` | `/alerts/{alert_id}/snapshot` | Xem ảnh chụp bằng chứng vi phạm của cảnh báo. |

### 4.7. Phân tích Video Ngoại tuyến (Batch Video Analysis)
| Method | Endpoint | Mô tả chức năng |
| :--- | :--- | :--- |
| `POST` | `/video-analysis` | Tải file video lên để bắt đầu tác vụ phân tích trong nền. |
| `GET` | `/video-analysis/{job_id}/status` | Theo dõi tiến độ xử lý của tác vụ phân tích video (Số frame, %). |
| `GET` | `/video-analysis/{job_id}/results` | Lấy kết quả phân tích hoàn chỉnh sau khi xử lý xong. |
| `GET` | `/video-analysis/{job_id}/frame` | Xem khung hình hiện tại đang được xử lý trong tác vụ. |
| `GET` | `/video-analysis/{job_id}/events/{event_id}/snapshot` | Lấy ảnh bằng chứng của sự kiện phát hiện trong video phân tích. |
| `DELETE` | `/video-analysis/{job_id}` | Hủy tác vụ và xóa dữ liệu tạm của tác vụ phân tích video. |

### 4.8. Quản lý Vùng cấm (Zones)
| Method | Endpoint | Mô tả chức năng |
| :--- | :--- | :--- |
| `POST` | `/zones` | Tạo vùng hạn chế mới cho một camera (Tọa độ các đỉnh đa giác JSON). |
| `GET` | `/zones` | Lấy danh sách vùng hạn chế (lọc theo camera_id). |
| `PATCH` | `/zones/{zone_id}` | Cập nhật tọa độ đa giác hoặc bật/tắt kích hoạt vùng cấm. |
| `DELETE` | `/zones/{zone_id}` | Xóa vùng hạn chế khỏi camera. |

### 4.9. Hỏi đáp Video An ninh (Video QA & RAG)
| Method | Endpoint | Mô tả chức năng |
| :--- | :--- | :--- |
| `POST` | `/qa/conversations` | Tạo một phiên hỏi đáp video mới. |
| `GET` | `/qa/conversations` | Lấy danh sách tất cả các phiên hỏi đáp đã tạo. |
| `GET` | `/qa/conversations/{conversation_id}` | Lấy chi tiết phiên hỏi đáp kèm toàn bộ lịch sử tin nhắn và bằng chứng. |
| `DELETE` | `/qa/conversations/{conversation_id}` | Xóa phiên hỏi đáp cùng toàn bộ video và tin nhắn liên quan. |
| `POST` | `/qa/conversations/{conversation_id}/videos` | Tải video lên phiên hỏi đáp để lập chỉ mục phục vụ hỏi đáp. |
| `GET` | `/qa/conversations/{conversation_id}/videos` | Lấy danh sách các video đã tải lên trong phiên hỏi đáp. |
| `GET` | `/qa/videos/{video_id}/status` | Theo dõi trạng thái lập chỉ mục (queued, processing, completed, failed). |
| `GET` | `/qa/videos/{video_id}/content` | **Truyền phát video (HTTP 206 Partial Content Streaming)** hỗ trợ tua mượt mà trên UI. |
| `DELETE` | `/qa/videos/{video_id}` | Xóa video đã upload khỏi phiên hỏi đáp. |
| `POST` | `/qa/videos/{video_id}/retry` | Thử lại quá trình lập chỉ mục cho video bị lỗi. |
| `POST` | `/qa/ask` | Đặt câu hỏi tự nhiên về video (kèm scope video cụ thể hoặc toàn bộ video). |
| `GET` | `/qa/evidences/{evidence_id}/snapshot` | Tải ảnh bằng chứng kèm Bounding Box nổi bật liên kết với câu trả lời. |

---

## 5. CƠ SỞ DỮ LIỆU SQLITE (DATABASE SCHEMA)

Cơ sở dữ liệu lưu tại `backend/data/surveillance.db` với **15 bảng dữ liệu chính**:

```
+-----------------------------------------------------------------------------------+
|                                  DATABASE SCHEMA                                  |
+-----------------------------------------------------------------------------------+
| 1. people                 : Danh sách thành viên (id, name, created_at)           |
| 2. face_embeddings        : Vector đặc trưng khuôn mặt (person_id, embedding_path)|
| 3. cameras                : Danh mục camera giám sát (id, name, source, location) |
| 4. surveillance_sessions  : Phiên giám sát realtime (camera_id, status, fps)      |
| 5. detection_logs         : Lịch sử nhận diện (session_id, member_id, confidence) |
| 6. alerts                 : Cảnh báo an ninh vi phạm (alert_type, snapshot_path)  |
| 7. zones                  : Vùng cấm đa giác (camera_id, polygon_json)            |
| 8. video_frames           : Khung hình trích xuất (session_or_video_id, timestamp)|
| 9. detected_entities      : Thực thể trong frame (clothing_color, movement, label)|
| 10. danger_threats        : Mối đe dọa thô (knife, weapon, fire, fighting, theft) |
| 11. security_events       : Sự kiện an ninh đã gom (start/end_time, confidence)   |
| 12. qa_conversations      : Phiên hỏi đáp video (id, title, created_at)           |
| 13. qa_messages           : Lịch sử câu hỏi & trả lời (query_vi, response_vi, type|
| 14. qa_evidences          : Bằng chứng thị giác (message_id, snapshot_path, bbox) |
| 15. qa_uploaded_videos    : Video tải lên hỏi đáp (video_id, status, indexed_frame|
+-----------------------------------------------------------------------------------+
```

---

## 6. CHỨC NĂNG CHI TIẾT TỪNG TỆP TRONG THƯ MỤC `backend/`

```
backend/
├── main.py                          # Khởi tạo ứng dụng FastAPI, đăng ký routers, quản lý vòng đời (lifespan)
├── app/
│   ├── config.py                    # Cấu hình biến môi trường, đường dẫn lưu trữ, ngưỡng nhận diện, CORS
│   ├── database.py                  # Khởi tạo SQLite, quản lý schema, migration, transaction context
│   ├── models.py                    # Định nghĩa các Enum (DetectionStatus, ThreatType, SecurityEventType, v.v.)
│   └── schemas.py                   # Định nghĩa Pydantic models cho Request / Response Validation
├── ai/
│   ├── contracts.py                 # Định nghĩa Dataclass cơ sở (BoundingBox, TrackedPerson, FrameAnalysis)
│   ├── person_tracker.py            # Bọc YOLOv8 + ByteTrack để theo dõi người qua từng khung hình
│   ├── face_detector.py             # Phát hiện khuôn mặt trong ảnh bằng InsightFace RetinaFace
│   ├── face_recognizer.py           # Trích xuất embedding SFace và so khớp nhận diện người
│   ├── face_cropper.py              # Căn chỉnh và cắt chuẩn hóa vùng khuôn mặt
│   ├── image_validator.py           # Kiểm tra chất lượng ảnh tải lên (độ phân giải, độ mờ, số lượng mặt)
│   ├── embedding_manager.py         # Quản lý lưu trữ/nạp các mảng vector .npy vào bộ nhớ
│   ├── recognition_buffer.py        # Cửa sổ trượt xác nhận nhận dạng chống nhấp nháy
│   ├── threat_detector.py           # Phát hiện vật thể nguy hiểm (dao, súng, lửa, khói) theo nhãn COCO
│   ├── action_detector.py           # Bộ kiểm tra hành vi (VideoMAE / Spatiotemporal Heuristics)
│   ├── attribute_extractor.py       # Phân tích màu áo/quần (HSV ColorAnalyzer), vận tốc, hướng di chuyển
│   └── analysis_engine.py           # Bộ điều phối phân tích tổng hợp khung hình kết hợp tracking + face + threat
├── camera/
│   └── webcam.py                    # Lớp điều khiển OpenCV VideoCapture, đọc frame, đo FPS, giải phóng nguồn
├── routes/
│   ├── system_routes.py             # Route /health, /health/readiness
│   ├── member_routes.py             # Route đăng ký, xem, xóa thành viên (/members)
│   ├── camera_routes.py             # Route thêm/sửa/xóa/test camera (/cameras)
│   ├── surveillance_routes.py       # Route điều khiển phiên giám sát thời gian thực (/surveillance)
│   ├── log_routes.py                # Route truy xuất lịch sử nhận diện và sự kiện (/logs)
│   ├── alert_routes.py              # Route quản lý cảnh báo an ninh (/alerts)
│   ├── video_analysis_routes.py     # Route phân tích video ngoại tuyến (/video-analysis)
│   ├── zone_routes.py               # Route quản lý vùng cấm đa giác (/zones)
│   └── qa_routes.py                 # Route hỏi đáp video, upload, stream HTTP 206, snapshot (/qa)
├── services/
│   ├── member_service.py            # Logic nghiệp vụ đăng ký thành viên, xử lý ảnh mẫu, trích xuất embedding
│   ├── gallery_service.py           # Logic quản lý thư viện khuôn mặt trong RAM, tính Cosine Similarity
│   ├── camera_service.py            # Logic nghiệp vụ camera, thử kết nối RTSP, bắt snapshot
│   ├── surveillance_manager.py      # Điều phối luồng nền chạy giám sát realtime, vòng lặp đọc camera
│   ├── live_event_service.py        # Logic phát hiện và xử lý sự kiện an ninh từ luồng trực tiếp
│   ├── temporary_event_collector.py # Bộ đệm lưu trữ sự kiện trong RAM trước khi flush xuống DB
│   ├── security_event_aggregator.py # Gom chuỗi phát hiện liên tục thành sự kiện có khoảng thời gian start-end
│   ├── zone_service.py              # Quản lý hình học vùng cấm, thuật toán Ray-Casting kiểm tra vi phạm
│   ├── log_service.py               # Truy vấn, phân trang, lọc nhật ký nhận diện và sự kiện
│   ├── alert_service.py             # Tạo mới, đánh dấu đã đọc, truy xuất cảnh báo
│   ├── video_analysis_manager.py    # Quản lý hàng đợi và tác vụ nền phân tích video ngoại tuyến
│   ├── frame_indexer_service.py     # Lập chỉ mục chi tiết video QA (YOLO + Color + Action + Threat)
│   ├── qa_video_index_manager.py    # Quản lý hàng đợi và tiến độ indexing video phục vụ hỏi đáp
│   ├── qa_snapshot_storage.py       # Quản lý thư mục và xóa dọn snapshot video QA an toàn
│   ├── qa_service.py                # Logic RAG Video QA: phân loại câu hỏi, truy vấn DB, gọi Gemini, sinh evidence
│   └── readiness_service.py         # Kiểm tra sức khỏe hệ thống phục vụ endpoint readiness
└── tests/                           # Hơn 105 bài kiểm thử tự động (Unit test & Integration test)
```

---

## 7. CHỨC NĂNG CHI TIẾT TỪNG TỆP TRONG THƯ MỤC `app_flutter/`

```
app_flutter/lib/
├── main.dart                        # Điểm khởi chạy Flutter, thiết lập MediaKit, khởi tạo Provider/Services
├── app.dart                         # Cấu hình MaterialApp, Theme, Định tuyến (Routing), Đa ngôn ngữ
├── core/
│   ├── api_config.dart              # Quản lý cấu hình URL backend (--dart-define=BACKEND_URL) và endpoint API
│   ├── app_localization.dart        # Hệ thống đa ngôn ngữ (Tiếng Việt / English), hàm tiện ích context.tr()
│   ├── app_settings.dart            # Lưu trữ cấu hình cài đặt cục bộ (SharedPreferences)
│   └── timestamp_formatter.dart     # Tiện ích định dạng ngày giờ, thời gian tương đối và mốc video (mm:ss)
├── models/
│   ├── member_model.dart            # Khai báo cấu trúc dữ liệu Thành viên (MemberModel, FaceImage)
│   ├── security_models.dart         # Cấu trúc Camera, Session, DetectionLog, Alert, Zone, SecurityEvent
│   └── qa_models.dart               # Cấu trúc phiên QA, Tin nhắn (QAMessage), Bằng chứng (QAEvidence), Video
├── services/
│   ├── member_service.dart          # Gọi HTTP API liên quan đến thành viên (đăng ký multipart, lấy danh sách, xóa)
│   ├── security_service.dart        # Gọi HTTP API camera, giám sát trực tiếp, nhật ký, cảnh báo, vùng cấm
│   └── qa_service.dart              # Gọi HTTP API tạo phiên QA, tải video, kiểm tra tiến độ, đặt câu hỏi, URL video
├── theme/
│   └── app_tokens.dart              # Hệ thống Design Tokens: Bảng màu (Teal, Dark surface, Danger), Bo góc, Font chữ
├── screens/
│   ├── main_shell.dart              # Giao diện khung chính (Shell): Thanh điều hướng Sidebar, Header, Status chip
│   ├── dashboard_screen.dart        # Màn hình Bảng điều khiển: Số liệu tổng quan, camera hoạt động, cảnh báo mới nhất
│   ├── members_screen.dart          # Màn hình Danh sách thành viên: Xem thẻ thành viên, số ảnh mẫu, xóa thành viên
│   ├── register_screen.dart         # Màn hình Đăng ký khuôn mặt: Form nhập tên, chọn nhiều ảnh, chụp ảnh webcam
│   ├── surveillance_screen.dart     # Màn hình Giám sát trực tiếp: Xem video camera, vẽ vùng cấm, bảng cảnh báo sống
│   ├── video_qa_screen.dart         # Màn hình Hỏi đáp Video AI: Chatbot RAG, upload video, player tua mượt mà, evidence cards
│   └── logs_screen.dart             # Màn hình Lịch sử: 3 tab (Nhật ký nhận diện, Cảnh báo, Sự kiện an ninh) kèm lọc
└── widgets/
    ├── app_message.dart             # Widget hiển thị thông báo biểu ngữ (Success / Error / Warning)
    ├── app_page.dart                # Khung chuẩn cho từng trang (tiêu đề, khoảng đệm, thanh công cụ)
    ├── connection_chip.dart         # Huy hiệu hiển thị trạng thái kết nối Backend (Online xanh / Offline đỏ)
    ├── empty_panel.dart             # Giao diện hiển thị trạng thái rỗng khi chưa có dữ liệu
    ├── header_block.dart            # Khối tiêu đề đầu trang đồng bộ giao diện
    ├── localized_text.dart          # Widget văn bản hỗ trợ tự động đổi ngôn ngữ
    ├── section_header.dart          # Tiêu đề phân đoạn nội dung
    ├── settings_panel.dart          # Bảng điều khiển cài đặt kết nối và cấu hình nhanh
    ├── snapshot_evidence.dart       # Widget hiển thị ảnh bằng chứng kèm bounding box khoanh vùng đối tượng
    ├── status_badge.dart            # Huy hiệu trạng thái nhiều màu (Known, Unknown, Resolved, Danger, v.v.)
    └── status_tile.dart             # Ô thẻ số liệu thống kê nhanh trên Dashboard
```

## 8. CÁCH TẢI CÁC MODELS DEEP LEARNING VỀ:
```
1. Tải file model face_recognition_sface_2021dec.onnx từ OpenCV Zoo (URL có sẵn trong cell A9 của notebook) và đặt vào đúng đường dẫn: backend/models/opencv/sface/face_recognition_sface_2021dec.onnx.
2. Các models yolo vào file notebook trong folder notebook sửa đường dẫn rồi chạy và tải về thư mục.
```
---


## 9. TÓM TẮT ĐIỂM ĐẶC TRƯNG NỔI BẬT CỦA HỆ THỐNG

1. **Hiệu năng cao trên phần cứng tầm trung:** Tối ưu hóa cho GPU dân dụng (như GTX 1650 4GB) bằng cách dùng YOLOv8 Nano, FP16 trên PyTorch/ONNX, và lazy load các mô hình nặng.
2. **Khả năng hoạt động linh hoạt (Hybrid AI):** Nếu có API Key Gemini và kết nối mạng, hệ thống tận dụng tối đa sức mạnh lập luận của Gemini 3.6 Flash. Khi không có mạng hoặc không có API Key, hệ thống tự động chuyển sang mô hình Heuristic và Rule-based cục bộ mà không làm gián đoạn người dùng.
3. **Cơ chế truyền phát Video 206 Partial Content:** Tự code bộ StreamingResponse xử lý byte-range, giải quyết triệt để lỗi không phát được các video ghi hình màn hình có metadata `moov` nằm ở đuôi file.
4. **Trực quan hóa bằng chứng rõ ràng:** Hỏi đáp an ninh không chỉ trả lời bằng văn bản đơn thuần mà luôn đính kèm mốc thời gian, tỷ lệ phần trăm tin cậy và ảnh chụp khoanh vùng đối tượng làm bằng chứng đối chiếu.
---
**Lưu ý các file notebook 5,6,7 có chữ new là so sánh các models phải chạy 10 lần và lấy kết quả trung bình để đảm bảo tính thuyết phục**
