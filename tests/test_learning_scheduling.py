from unittest.mock import patch


def test_runs_when_nothing_has_run_today():
    from app.learning.scheduling import run_scheduled_analysis
    from app.persistence import db as db_module

    db_module.init_db()
    with patch("app.learning.scheduling.run_analysis") as mock_run:
        from app.persistence.models import AnalysisRun

        mock_run.return_value = AnalysisRun(id=1, trigger="scheduled", status="success", recommendations_created=2)
        result = run_scheduled_analysis()

    assert result["skipped"] is False
    assert mock_run.call_count == 1


def test_skips_when_a_scheduled_run_already_happened_today():
    from app.learning.scheduling import run_scheduled_analysis
    from app.persistence import db as db_module
    from app.persistence.models import AnalysisRun

    db_module.init_db()
    with db_module.get_session() as session:
        session.add(AnalysisRun(trigger="scheduled", status="success"))
        session.commit()

    with patch("app.learning.scheduling.run_analysis") as mock_run:
        result = run_scheduled_analysis()

    assert result["skipped"] is True
    assert mock_run.call_count == 0


def test_a_manual_run_earlier_today_does_not_block_the_scheduled_one():
    from app.learning.scheduling import run_scheduled_analysis
    from app.persistence import db as db_module
    from app.persistence.models import AnalysisRun

    db_module.init_db()
    with db_module.get_session() as session:
        session.add(AnalysisRun(trigger="manual", status="success"))
        session.commit()

    with patch("app.learning.scheduling.run_analysis") as mock_run:
        from app.persistence.models import AnalysisRun as AR

        mock_run.return_value = AR(id=1, trigger="scheduled", status="success")
        result = run_scheduled_analysis()

    assert result["skipped"] is False
    assert mock_run.call_count == 1
