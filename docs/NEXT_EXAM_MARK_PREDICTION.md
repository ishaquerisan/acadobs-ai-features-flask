# Student Subject-Wise Next Exam Mark Prediction — Documentation

> **Disclaimer:** Predicted marks are **Estimated Next Exam Marks** — an academic progress indicator based on recent assessment and homework evidence, not a guaranteed examination result.

---

## 1. Architecture (Stateless, On-Demand Calculation)

All predictions are computed **on the fly** when the `GET` endpoints are called using live Acadobs MySQL tables (`marks`, `internal_marks`, `exams`, `homeworks`, `homework_assignments`, `students`, `subjects`, `classes`, `schools`).

- **No new database tables or migrations are required.**
- **No existing tables are altered or overwritten.**
- Class-wise queries require `subject_id` and use 2 bulk SQL queries (zero N+1) so real-time calculation stays fast.

---

## 2. Calculation Formula

### Normalization
$$\text{Normalized Mark (\%)} = \frac{\text{Marks Obtained}}{\text{Maximum Marks}} \times 100$$

### Regular Internal Assessments (`exam_id IS NULL`, strictly after `baseline_exam_date`)
For $n$ chronologically ordered post-exam regular internal assessments ($i = 0, \dots, n-1$, oldest to newest):
$$w_i = 1 + i \cdot \alpha \quad (\text{default } \alpha = 0.25)$$
$$\text{Regular Internal Average} = \frac{\sum_{i=0}^{n-1} w_i \cdot p_i}{\sum_{i=0}^{n-1} w_i}$$

### Post-Exam Homework Performance
- Only teacher-reviewed points (`1 <= points <= 5`) are scored: `(Earned Points / Max Points) * 100`.
- `is_seen` is strictly never treated as completion.
- Default `points = 0` is never treated as a confirmed zero score.
- If no reviewed homework exists, homework is marked unavailable (`null`, never `0`).

### Weighted Prediction Formula

| Component | Default Weight | Env Variable |
|---|---:|---|
| Latest Main/Term Exam Baseline | **35%** | `PREDICTION_WEIGHT_MAIN_EXAM` |
| Regular Internal Assessments (`exam_id IS NULL`) | **50%** *(highest)* | `PREDICTION_WEIGHT_REGULAR_INTERNAL` |
| Post-Exam Homework Performance | **15%** | `PREDICTION_WEIGHT_HOMEWORK` |

$$\text{Predicted Percentage} = (\text{Baseline \%} \times 0.35) + (\text{Regular Internal Avg} \times 0.50) + (\text{Homework \%} \times 0.15)$$

$$\text{Predicted Marks} = \frac{\text{Predicted Percentage} \times \text{Target Max Marks}}{100}$$

### Missing Component Handling
- **No Main/Term baseline**: Returns `calculation_status = "insufficient_data"`.
- **Homework unavailable**: Weights renormalize across Main Exam ($0.35/0.85$) and Regular Internals ($0.50/0.85$).
- **Regular internals unavailable**: Confidence is set to `low`, and weights renormalize to Main Exam ($70\%$) and Homework ($30\%$) so homework alone never dominates.

---

## 3. REST API Endpoints

All `/api/v1/*` endpoints enforce Acadobs JWT authentication (`Authorization: Bearer <token>`) and strict school/class/guardian isolation.

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/v1/students/{student_id}/next-exam-predictions` | Calculate & return all subject-wise predictions for a student |
| `GET` | `/api/v1/students/{student_id}/subjects/{subject_id}/next-exam-prediction` | Calculate & return detailed breakdown for one student & subject |
| `GET` | `/api/v1/classes/{class_id}/next-exam-predictions?subject_id={subject_id}` | Calculate & return paginated class-wise predictions for a required `subject_id` |
| `GET` | `/dashboard/next-exam-predictions` | Interactive student-wise & class-wise **Estimated Next Exam Marks** dashboard |
