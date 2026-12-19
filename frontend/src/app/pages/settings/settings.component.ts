import { Component, inject, OnInit } from '@angular/core';
import { AsyncPipe } from '@angular/common';
import { AuthService } from '../../core/services/auth.service';
import { PushService } from '../../core/services/push.service';

@Component({
  selector: 'app-settings',
  standalone: true,
  imports: [AsyncPipe],
  templateUrl: './settings.component.html',
  styleUrl: './settings.component.scss'
})
export class SettingsComponent implements OnInit {
  authService = inject(AuthService);
  push = inject(PushService);

  ngOnInit(): void {
    if (this.push.enabled()) void this.push.loadPrefs();
  }
}
