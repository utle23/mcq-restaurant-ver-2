# Đưa MCQ RESTAURANT lên Render, từ A đến Z

Một app cho cả ba quán Mirrabooka, Morley và Subiaco. Mọi người đăng nhập ở
MCQ Master App rồi bấm ô MCQ RESTAURANT.

| Phần | Đặt ở đâu | Mỗi tháng |
|---|---|---|
| Website | Web service mới `mcq-restaurant`, gói Starter, Singapore | US$7 |
| Dữ liệu và ảnh mới | Ổ đĩa 1 GB gắn vào website | US$0.25 |
| Ảnh cũ hơn | Thư mục `/mcq-restaurant` trong tài khoản ImageKit đang dùng | $0, nếu chưa vượt gói |

Trang cũ trên PythonAnywhere vẫn chạy bình thường trong lúc thử.

## A. Chuẩn bị

1. **GitHub**: mở repo `mcq-restaurant-ver-2` (tên cũ: `mcq-mirrabooka`) → Settings → General → kéo xuống cuối →
   Change visibility → Make private.
2. **Mã bí mật chung**: trên máy Mac mở Terminal, gõ `openssl rand -hex 32`.
   Chép dòng hiện ra vào chỗ an toàn. Dùng ở bước B và C. Đừng gửi cho ai.
3. Mã của app phải có trên GitHub, nhánh `render-launch`.

## B. Tạo app trên Render

1. Vào Render → **New** → **Blueprint**.
2. Chọn repo `mcq-restaurant-ver-2`. Nếu không thấy, bấm **Configure account** để cho Render đọc repo này.
3. Branch: chọn **render-launch**. Render đọc file `render.yaml` và điền sẵn:
   Starter, Singapore, ổ đĩa 1 GB.
4. Render hỏi ba giá trị:
   - `MCQ_RESTAURANT_SSO_SECRET`: mã bí mật ở bước A2
   - `IMAGEKIT_URL_ENDPOINT` và `IMAGEKIT_PRIVATE_KEY`: chép từ dịch vụ `mcq-supermarket` → Environment
5. Bấm **Apply**, chờ tới khi hiện **Live**.
6. Chép địa chỉ của app, dạng `https://mcq-restaurant….onrender.com`. Mở thử:
   phải thấy trang MCQ RESTAURANT có nút **Sign in at MCQ Operation Management**.

## C. Nối với MCQ Master App

1. Render → `mcq-supermarket` → **Environment** → thêm hai dòng:
   - `MCQ_RESTAURANT_SSO_SECRET`: cùng mã bí mật ở bước A2
   - `RESTAURANT_URL`: địa chỉ ở bước B6
2. Bấm **Save**. App siêu thị tự khởi động lại.
3. Phần MCQ RESTAURANT của app siêu thị phải được đưa lên thì mới thấy ô mới.
4. Đăng nhập Master App bằng tài khoản **Super** của mình → ô MCQ RESTAURANT → phải vào được và thấy cả ba quán.

## D. Đưa dữ liệu cũ vào

1. PythonAnywhere → **Consoles** → **Bash**, dán cả dòng này rồi Enter:

   ```
   python3 -c "import sqlite3,glob,os;h=os.path.expanduser('~');p=max(glob.glob(h+'/**/mcq_restaurant.db',recursive=True),key=os.path.getsize);d=sqlite3.connect(h+'/mcq_export.db');sqlite3.connect(p).backup(d);d.close();print('OK',p,os.path.getsize(h+'/mcq_export.db')//1024,'KB')"
   ```

   Phải thấy chữ **OK**. Đừng tải thẳng `mcq_restaurant.db`, vì file đó có thể thiếu phần mới nhất.
2. PythonAnywhere → **Files** → tải `mcq_export.db` về máy. Trong file có dữ liệu nhân viên,
   nên đừng gửi qua chat hay email.
3. App mới, đăng nhập Super → menu trái → **MANAGEMENT** → **Bring in old data** → chọn file → gõ `REPLACE` → **Replace the data**.
   Lúc thử, để nguyên dấu tick giữ email tắt.
4. Trang đó hiện số checklist và ngày mới nhất của từng quán để so với trang cũ.

Nhân viên, checklist, nhiệt độ, packaging order, prep, giá món… đều sang theo.
Ảnh cũ không sang: bản ghi cũ báo thiếu ảnh.

## E. Cấp quyền và thử

1. Master App (Super) → Account Management → **MCQ Restaurant access** → chọn quán và mức
   Staff, Kitchen hoặc Admin cho từng tài khoản.
2. Đăng nhập bằng một tài khoản của quán: chỉ ô MCQ RESTAURANT mở được, và chỉ thấy Mirrabooka.
3. Nộp thử một checklist có ảnh. Sau khoảng một phút, trang **Data Management** không còn báo
   ảnh đang chờ lên ImageKit.

## F. Ngày chuyển hẳn sang app mới

1. Chọn lúc quán đóng cửa và dặn mọi người ngừng nhập ở trang cũ.
2. Làm lại phần D để lấy dữ liệu mới nhất. Mọi thứ nhập thử ở app mới sẽ bị thay.
   Lần này **bỏ** dấu tick để email chạy lại.
3. cron-job.org: thay địa chỉ báo cáo hằng ngày bằng địa chỉ mới trong trang Email Settings
   của từng quán và trang Daily Digest của Super.
4. Biểu tượng app cũ trên điện thoại: xoá, dùng biểu tượng của trang chính. Face ID cũng dùng ở trang chính.
5. Giữ trang cũ vài tuần. Nếu có sự cố, quay lại dùng trang cũ được ngay.

## Cần biết

- Chỉ có một cửa vào: đăng nhập ở trang chính. Mật khẩu quán kiểu cũ và Face ID riêng của app nhà hàng đều tắt.
- Mỗi lần đưa bản mới lên, app dừng một lúc ngắn. Nên làm ngoài giờ bận.
- Render tự chép lưu ổ đĩa mỗi ngày và giữ 7 ngày. Ổ đĩa chỉ tăng được, không giảm được.
- Nếu đổi khoá ImageKit, phải đổi ở mọi app đang dùng chung tài khoản.
